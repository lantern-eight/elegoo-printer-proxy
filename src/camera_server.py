'''The camera listener: serves the shared stream on the printer's own port.

Clients (the slicer, Home Assistant, a browser, a detector) were written
against the printer's MJPEG server, so this answers the way the printers
do: any GET returns the stream, as plain `multipart/x-mixed-replace` with
`Connection: close`. It is a raw asyncio server rather than an aiohttp
app because aiohttp would add chunked transfer encoding, which the
printers do not use and which a client reading the socket by hand cannot
parse.

Frames come from CameraMux, so every client here shares the one printer
connection.
'''

from __future__ import annotations

import asyncio
import contextlib
import logging

from .camera_mux import CameraMux, CameraMuxStoppedError, TooManyViewersError

logger = logging.getLogger(__name__)

# The delimiter this server writes between frames. Viewers read it from the
# Content-Type header, so it does not have to match the printer's.
_BOUNDARY = b'frame'

_MAX_REQUEST_HEAD_BYTES = 16 * 1024
_ALLOWED_METHODS = (b'GET', b'HEAD', b'OPTIONS')

# Response headers copied from the printers (CC2 02.01.01.13, CC1 V1.4.49):
# neither sends CORS headers, both forbid caching.
_STREAM_HEAD = (
  b'HTTP/1.1 200 OK\r\n'
  b'Cache-Control: no-cache\r\n'
  b'Pragma: no-cache\r\n'
  b'Connection: close\r\n'
  b'Content-Type: multipart/x-mixed-replace; boundary=' + _BOUNDARY + b'\r\n'
  b'\r\n'
)


def _error_head(status: str, extra_headers: bytes = b'') -> bytes:
  return (
    f'HTTP/1.1 {status}\r\n'.encode()
    + extra_headers
    + b'Connection: close\r\nContent-Length: 0\r\n\r\n'
  )


_BAD_REQUEST = _error_head('400 Bad Request')
_METHOD_NOT_ALLOWED = _error_head(
  '405 Method Not Allowed', b'Allow: GET, HEAD, OPTIONS\r\n'
)
_TOO_MANY_VIEWERS = _error_head('503 Service Unavailable')


def encode_frame(jpeg: bytes) -> bytes:
  '''One frame as a multipart part, framed the way both printers frame it.'''
  return (
    b'--'
    + _BOUNDARY
    + b'\r\nContent-Type: image/jpeg\r\n'
    + f'Content-Length: {len(jpeg)}\r\n\r\n'.encode()
    + jpeg
    + b'\r\n'
  )


class CameraServer:
  def __init__(
    self,
    mux: CameraMux,
    port: int,
    *,
    host: str = '0.0.0.0',
    request_timeout_seconds: float = 10.0,
    write_timeout_seconds: float = 10.0,
  ) -> None:
    '''
    request_timeout_seconds: a client that has not sent its request by then
      is dropped.
    write_timeout_seconds: a viewer that accepts no data for this long is
      dropped, so a stalled client cannot hold its place forever.
    '''
    self._mux = mux
    self._host = host
    self._port = port
    self._request_timeout_seconds = request_timeout_seconds
    self._write_timeout_seconds = write_timeout_seconds
    self._server: asyncio.Server | None = None
    self._client_tasks: set[asyncio.Task] = set()

  @property
  def port(self) -> int:
    '''The port actually bound (differs from the requested one when that is 0).'''
    assert self._server is not None
    return self._server.sockets[0].getsockname()[1]

  async def start(self) -> None:
    self._server = await asyncio.start_server(
      self._on_connect,
      self._host,
      self._port,
      limit=_MAX_REQUEST_HEAD_BYTES,
    )
    logger.info('Camera sharing listening on :%d', self.port)

  async def stop(self) -> None:
    '''Stop listening and disconnect every viewer.'''
    server, self._server = self._server, None
    if server is None:
      return
    server.close()
    for task in list(self._client_tasks):
      task.cancel()
    await asyncio.gather(*self._client_tasks, return_exceptions=True)
    await server.wait_closed()

  # ---- one client ----

  async def _on_connect(
    self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
  ) -> None:
    task = asyncio.current_task()
    assert task is not None
    self._client_tasks.add(task)
    peer = writer.get_extra_info('peername')
    try:
      await self._serve(reader, writer, peer)
    except (ConnectionError, TimeoutError):
      logger.debug('Camera: viewer %s went away', peer)
    except asyncio.CancelledError:
      pass  # server shutting down
    except Exception:
      logger.exception('Camera: unexpected error serving viewer %s', peer)
    finally:
      self._client_tasks.discard(task)
      writer.close()
      with contextlib.suppress(ConnectionError, asyncio.CancelledError):
        await writer.wait_closed()

  async def _serve(
    self,
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
    peer: object,
  ) -> None:
    method = await self._read_request_method(reader)
    if method is None:
      await self._send(writer, _BAD_REQUEST)
      return
    if method not in _ALLOWED_METHODS:
      await self._send(writer, _METHOD_NOT_ALLOWED)
      return
    if method != b'GET':
      await self._send(writer, _STREAM_HEAD)
      return

    try:
      async with self._mux.viewer() as viewer:
        logger.info('Camera: viewer %s joined', peer)
        try:
          await self._send(writer, _STREAM_HEAD)
          await self._stream_until_gone(viewer, reader, writer)
        finally:
          logger.info('Camera: viewer %s left', peer)
    except TooManyViewersError:
      logger.warning('Camera: turned viewer %s away, too many viewers', peer)
      await self._send(writer, _TOO_MANY_VIEWERS)
    except CameraMuxStoppedError:
      return

  async def _read_request_method(self, reader: asyncio.StreamReader) -> bytes | None:
    '''Read the request head. Returns the method, or None if it is not HTTP.

    Raises ConnectionError or TimeoutError when the client gives up or sends
    nothing; those clients are dropped without an answer.
    '''
    try:
      async with asyncio.timeout(self._request_timeout_seconds):
        head = await reader.readuntil(b'\r\n\r\n')
    except asyncio.IncompleteReadError as error:
      raise ConnectionError('client closed before sending a request') from error
    except asyncio.LimitOverrunError as error:
      raise ConnectionError('request head too large') from error
    request_line = head.split(b'\r\n', 1)[0].split(b' ')
    if len(request_line) != 3 or not request_line[2].startswith(b'HTTP/'):
      return None
    return request_line[0].upper()

  async def _stream_until_gone(
    self,
    viewer,
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
  ) -> None:
    '''Send frames until the client disconnects or stops accepting data.'''
    sending = asyncio.create_task(self._send_frames(viewer, writer))
    client_gone = asyncio.create_task(_wait_for_disconnect(reader))
    try:
      await asyncio.wait({sending, client_gone}, return_when=asyncio.FIRST_COMPLETED)
    finally:
      for task in (sending, client_gone):
        task.cancel()
      results = await asyncio.gather(sending, client_gone, return_exceptions=True)
    for result in results:
      if isinstance(result, Exception) and not isinstance(
        result, CameraMuxStoppedError
      ):
        raise result

  async def _send_frames(self, viewer, writer: asyncio.StreamWriter) -> None:
    while True:
      frame = await viewer.next_frame()
      await self._send(writer, encode_frame(frame.jpeg))

  async def _send(self, writer: asyncio.StreamWriter, data: bytes) -> None:
    writer.write(data)
    async with asyncio.timeout(self._write_timeout_seconds):
      await writer.drain()


async def _wait_for_disconnect(reader: asyncio.StreamReader) -> None:
  '''Return when the client closes its side.

  Without this a viewer that leaves while the printer is silent would keep
  its place, because nothing is being written to notice the closed socket.
  '''
  with contextlib.suppress(ConnectionError):
    while await reader.read(1024):
      pass  # ignore anything else the client sends
