'''Fake printer camera for tests.

A raw asyncio server that speaks the MJPEG dialects captured from real
printers (see README, "Camera sharing"):

  • CC2: HTTP/1.1, ``boundary=frame``, delimiter line ``--frame``
  • CC1: HTTP/1.0, declares ``boundary=--foo`` and sends ``--foo``

It counts connections so tests can assert that many viewers share one
printer connection, and it can misbehave on demand (stay silent, refuse
with HTTP 500, reset, or drop mid-stream). Setting `awake` to False makes
it behave like a CC1 whose camera is off, in either of the two ways a real
one does (firmware V1.4.49):

  • after power-on: connections are answered 200 and no frames are sent
    until it is switched on, when they start on the open connections
  • after a client switched it off (`refuses_when_off`): connections are
    answered HTTP 500 `camera not ready`. A fifth viewer gets the same
    status with `too many client`.
'''

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Awaitable, Callable

CC2_DIALECT = {
  'status_line': b'HTTP/1.1 200 OK',
  'declared_boundary': b'frame',
  'delimiter': b'--frame',
}
CC1_DIALECT = {
  'status_line': b'HTTP/1.0 200 OK',
  'declared_boundary': b'--foo',
  'delimiter': b'--foo',
}

STREAM = 'stream'  # send frames forever
SILENT = 'silent'  # answer 200, then send nothing
REFUSE = 'refuse'  # answer HTTP 500 and hold the socket (a full CC1)
RESET = 'reset'  # drop the connection before answering (a full CC2)


def make_jpeg(number: int) -> bytes:
  '''A tiny, unique stand-in for a JPEG: SOI marker, label, EOI marker.'''
  return b'\xff\xd8' + f'frame-{number:06d}'.encode() + b'\xff\xd9'


def jpeg_number(jpeg: bytes) -> int:
  '''Inverse of make_jpeg; fails loudly on a torn or foreign frame.'''
  assert jpeg.startswith(b'\xff\xd8frame-'), jpeg[:20]
  assert jpeg.endswith(b'\xff\xd9'), jpeg[-20:]
  return int(jpeg[8:-2])


def encode_part(jpeg: bytes, *, delimiter: bytes, content_length: bool = True) -> bytes:
  '''One multipart part exactly as the printers frame it.'''
  headers = b'Content-Type: image/jpeg\r\n'
  if content_length:
    headers += f'Content-Length: {len(jpeg)}\r\n'.encode()
  return delimiter + b'\r\n' + headers + b'\r\n' + jpeg + b'\r\n'


class FakePrinterCamera:
  def __init__(
    self,
    *,
    dialect: dict[str, bytes] = CC2_DIALECT,
    content_length: bool = True,
    frame_interval: float = 0.005,
    behavior: str = STREAM,
  ) -> None:
    self.dialect = dialect
    self.content_length = content_length
    self.frame_interval = frame_interval
    # What to do with each new connection. Tests may swap this while running,
    # or set `script` to give the first few connections their own behavior.
    self.behavior = behavior
    self.script: list[str] = []
    # Stop sending after this many frames on a connection, then close it.
    self.frames_per_connection: int | None = None
    # False: the camera is off. Streams stay open and send nothing, or with
    # refuses_when_off, new connections are answered HTTP 500.
    self.awake = True
    self.refuses_when_off = False
    self.connections_opened = 0
    self.active_connections = 0
    self._frame_number = 0
    self._server: asyncio.Server | None = None
    self._tasks: set[asyncio.Task] = set()

  @property
  def port(self) -> int:
    assert self._server is not None
    return self._server.sockets[0].getsockname()[1]

  @property
  def url(self) -> str:
    return f'http://127.0.0.1:{self.port}/video'

  async def start(self) -> FakePrinterCamera:
    self._server = await asyncio.start_server(self._on_connect, '127.0.0.1', 0)
    return self

  async def stop(self) -> None:
    assert self._server is not None
    self._server.close()
    for task in list(self._tasks):
      task.cancel()
    await asyncio.gather(*self._tasks, return_exceptions=True)
    await self._server.wait_closed()

  async def _on_connect(
    self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
  ) -> None:
    task = asyncio.current_task()
    assert task is not None
    self._tasks.add(task)
    self.connections_opened += 1
    self.active_connections += 1
    behavior = self.script.pop(0) if self.script else self.behavior
    if not self.awake and self.refuses_when_off:
      behavior = REFUSE
    try:
      await self._serve(reader, writer, behavior)
    except (ConnectionError, asyncio.CancelledError):
      pass
    finally:
      self.active_connections -= 1
      self._tasks.discard(task)
      writer.close()
      with contextlib.suppress(ConnectionError, asyncio.CancelledError):
        await writer.wait_closed()

  async def _serve(
    self,
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
    behavior: str,
  ) -> None:
    await reader.readuntil(b'\r\n\r\n')
    if behavior == RESET:
      writer.transport.abort()
      return
    if behavior == REFUSE:
      writer.write(
        b'HTTP/1.1 500 Internal Server Error\r\n'
        b'Content-Length: 16         \r\n\r\ncamera not ready'
      )
      await writer.drain()
      await reader.read()  # hold the socket until the client gives up
      return

    writer.write(
      self.dialect['status_line']
      + b'\r\nCache-Control: no-cache\r\nPragma: no-cache\r\n'
      + b'Content-Type: multipart/x-mixed-replace; boundary='
      + self.dialect['declared_boundary']
      + b'\r\n\r\n'
    )
    await writer.drain()
    if behavior == SILENT:
      await reader.read()
      return

    sent = 0
    while self.frames_per_connection is None or sent < self.frames_per_connection:
      if not self.awake:
        await asyncio.sleep(self.frame_interval)
        continue
      self._frame_number += 1
      writer.write(
        encode_part(
          make_jpeg(self._frame_number),
          delimiter=self.dialect['delimiter'],
          content_length=self.content_length,
        )
      )
      await writer.drain()
      sent += 1
      await asyncio.sleep(self.frame_interval)


async def wait_until(
  predicate: Callable[[], bool] | Callable[[], Awaitable[bool]],
  *,
  within_seconds: float = 2.0,
  message: str = 'condition',
) -> None:
  '''Poll *predicate* until it is true; fail the test after *within_seconds*.'''
  deadline = asyncio.get_running_loop().time() + within_seconds
  while True:
    result = predicate()
    if asyncio.iscoroutine(result):
      result = await result
    if result:
      return
    if asyncio.get_running_loop().time() > deadline:
      raise AssertionError(f'timed out waiting for {message}')
    await asyncio.sleep(0.005)
