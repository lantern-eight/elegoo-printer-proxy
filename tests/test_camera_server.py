'''Tests for the camera listener that viewers connect to.

Clients here are raw sockets, so the tests see the exact bytes a viewer
would: the response has to look like the printer's own (plain multipart,
no chunked encoding) because the slicer and Home Assistant were written
against the printer.
'''

from __future__ import annotations

import asyncio
import contextlib

import pytest

from src.camera_mux import CameraMux, read_frames
from src.camera_server import CameraServer
from tests.camera_fakes import (
  SILENT,
  FakePrinterCamera,
  jpeg_number,
  wait_until,
)

# ------------------------------------------------------------------
# Helpers
# ------------------------------------------------------------------


@contextlib.asynccontextmanager
async def _running(camera: FakePrinterCamera | None = None, **server_options):
  '''Fake printer camera + mux + camera server on a free port.'''
  camera = camera or FakePrinterCamera()
  await camera.start()
  mux = CameraMux(
    camera.url,
    idle_close_seconds=0.05,
    silence_seconds=30,
    max_viewers=server_options.pop('max_viewers', 32),
  )
  await mux.start()
  server = CameraServer(mux, 0, host='127.0.0.1', **server_options)
  await server.start()
  try:
    yield server, mux, camera
  finally:
    await server.stop()
    await mux.stop()
    await camera.stop()


class _Client:
  '''A raw HTTP client: send a request head, read the response by hand.'''

  def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
    self.reader = reader
    self.writer = writer

  @classmethod
  async def connect(cls, port: int, request: bytes | None = None) -> _Client:
    reader, writer = await asyncio.open_connection('127.0.0.1', port)
    client = cls(reader, writer)
    if request is not None:
      writer.write(request)
      await writer.drain()
    return client

  async def read_head(self) -> tuple[bytes, dict[bytes, bytes]]:
    async with asyncio.timeout(2):
      head = await self.reader.readuntil(b'\r\n\r\n')
    status_line, *header_lines = head[:-4].split(b'\r\n')
    headers = {}
    for line in header_lines:
      name, _, value = line.partition(b':')
      headers[name.strip().lower()] = value.strip()
    return status_line, headers

  async def _body_chunks(self):
    while chunk := await self.reader.read(65536):
      yield chunk

  async def read_frames(self, count: int) -> list[bytes]:
    frames = []
    async with asyncio.timeout(2):
      async for jpeg in read_frames(self._body_chunks()):
        frames.append(jpeg)
        if len(frames) == count:
          break
    return frames

  async def read_to_end(self) -> bytes:
    async with asyncio.timeout(2):
      return await self.reader.read()

  async def close(self) -> None:
    self.writer.close()
    with contextlib.suppress(ConnectionError):
      await self.writer.wait_closed()


def _get(path: str = '/?action=stream') -> bytes:
  return f'GET {path} HTTP/1.1\r\nHost: printer\r\n\r\n'.encode()


# ------------------------------------------------------------------
# Serving the stream
# ------------------------------------------------------------------


class TestStream:
  @pytest.mark.asyncio
  async def test_get_returns_the_stream_like_the_printer_does(self):
    async with _running() as (server, _mux, _camera):
      client = await _Client.connect(server.port, _get())
      status_line, headers = await client.read_head()
      assert status_line == b'HTTP/1.1 200 OK'
      assert headers[b'content-type'] == b'multipart/x-mixed-replace; boundary=frame'
      assert headers[b'connection'] == b'close'
      assert headers[b'cache-control'] == b'no-cache'
      # The printers send plain multipart; chunked encoding would break
      # clients that read the socket themselves.
      assert b'transfer-encoding' not in headers
      assert b'content-length' not in headers
      frames = await client.read_frames(3)
      numbers = [jpeg_number(jpeg) for jpeg in frames]
      assert numbers == sorted(set(numbers))
      await client.close()

  @pytest.mark.asyncio
  @pytest.mark.parametrize('path', ['/', '/video', '/?action=stream', '/any/thing?x=1'])
  async def test_every_path_returns_the_stream(self, path):
    async with _running() as (server, _mux, _camera):
      client = await _Client.connect(server.port, _get(path))
      status_line, _headers = await client.read_head()
      assert status_line == b'HTTP/1.1 200 OK'
      assert len(await client.read_frames(1)) == 1
      await client.close()

  @pytest.mark.asyncio
  async def test_parts_are_framed_like_the_printers(self):
    async with _running() as (server, _mux, _camera):
      client = await _Client.connect(server.port, _get())
      await client.read_head()
      async with asyncio.timeout(2):
        delimiter = await client.reader.readuntil(b'\r\n')
        content_type = await client.reader.readuntil(b'\r\n')
        content_length = await client.reader.readuntil(b'\r\n')
        blank = await client.reader.readuntil(b'\r\n')
        length = int(content_length.split(b':')[1])
        jpeg = await client.reader.readexactly(length)
        after = await client.reader.readexactly(2)
      assert delimiter == b'--frame\r\n'
      assert content_type == b'Content-Type: image/jpeg\r\n'
      assert blank == b'\r\n'
      assert jpeg_number(jpeg) >= 1
      assert after == b'\r\n'
      await client.close()

  @pytest.mark.asyncio
  async def test_many_clients_share_one_printer_connection(self):
    async with _running() as (server, mux, camera):
      clients = [await _Client.connect(server.port, _get()) for _ in range(5)]
      for client in clients:
        await client.read_head()
        assert len(await client.read_frames(2)) == 2
      assert camera.connections_opened == 1
      assert mux.stats()['viewers'] == 5
      for client in clients:
        await client.close()

  @pytest.mark.asyncio
  async def test_client_stays_connected_while_the_printer_is_silent(self):
    async with _running(FakePrinterCamera(behavior=SILENT)) as (server, mux, _camera):
      client = await _Client.connect(server.port, _get())
      status_line, _headers = await client.read_head()
      assert status_line == b'HTTP/1.1 200 OK'
      await asyncio.sleep(0.1)
      assert mux.stats()['viewers'] == 1
      await client.close()

  @pytest.mark.asyncio
  async def test_client_leaving_frees_its_place(self):
    async with _running() as (server, mux, camera):
      client = await _Client.connect(server.port, _get())
      await client.read_head()
      await client.read_frames(1)
      await client.close()
      await wait_until(lambda: mux.stats()['viewers'] == 0, message='viewer left')
      await wait_until(
        lambda: camera.active_connections == 0, message='printer connection closed'
      )

  @pytest.mark.asyncio
  async def test_client_leaving_during_silence_frees_its_place(self):
    # No frames are being written, so the server has to notice the
    # disconnect by itself rather than through a failed write.
    async with _running(FakePrinterCamera(behavior=SILENT)) as (server, mux, _camera):
      client = await _Client.connect(server.port, _get())
      await client.read_head()
      await wait_until(lambda: mux.stats()['viewers'] == 1, message='viewer joined')
      await client.close()
      await wait_until(lambda: mux.stats()['viewers'] == 0, message='viewer left')


# ------------------------------------------------------------------
# Other requests
# ------------------------------------------------------------------


class TestOtherRequests:
  @pytest.mark.asyncio
  @pytest.mark.parametrize('method', ['HEAD', 'OPTIONS'])
  async def test_head_and_options_get_headers_only(self, method):
    async with _running() as (server, mux, camera):
      request = f'{method} / HTTP/1.1\r\nHost: printer\r\n\r\n'.encode()
      client = await _Client.connect(server.port, request)
      status_line, headers = await client.read_head()
      assert status_line == b'HTTP/1.1 200 OK'
      assert headers[b'content-type'].startswith(b'multipart/x-mixed-replace')
      assert await client.read_to_end() == b''
      assert camera.connections_opened == 0
      assert mux.stats()['viewers'] == 0

  @pytest.mark.asyncio
  async def test_other_methods_are_refused(self):
    async with _running() as (server, _mux, camera):
      request = b'POST /upload HTTP/1.1\r\nHost: printer\r\nContent-Length: 0\r\n\r\n'
      client = await _Client.connect(server.port, request)
      status_line, headers = await client.read_head()
      assert status_line == b'HTTP/1.1 405 Method Not Allowed'
      assert headers[b'allow'] == b'GET, HEAD, OPTIONS'
      assert await client.read_to_end() == b''
      assert camera.connections_opened == 0

  @pytest.mark.asyncio
  async def test_viewers_beyond_the_limit_get_503(self):
    async with _running(max_viewers=1) as (server, _mux, _camera):
      first = await _Client.connect(server.port, _get())
      await first.read_head()
      await first.read_frames(1)
      second = await _Client.connect(server.port, _get())
      status_line, headers = await second.read_head()
      assert status_line == b'HTTP/1.1 503 Service Unavailable'
      assert headers[b'connection'] == b'close'
      assert await second.read_to_end() == b''
      await first.close()

  @pytest.mark.asyncio
  async def test_request_that_is_not_http_is_dropped(self):
    async with _running() as (server, mux, _camera):
      client = await _Client.connect(server.port, b'\x16\x03\x01 not http\r\n\r\n')
      status_line, _headers = await client.read_head()
      assert status_line == b'HTTP/1.1 400 Bad Request'
      assert await client.read_to_end() == b''
      assert mux.stats()['viewers'] == 0

  @pytest.mark.asyncio
  async def test_oversized_request_head_is_dropped(self):
    async with _running() as (server, mux, _camera):
      client = await _Client.connect(server.port)
      client.writer.write(b'GET / HTTP/1.1\r\nX-Padding: ' + b'x' * 100_000)
      with contextlib.suppress(ConnectionError):
        await client.writer.drain()
        assert await client.read_to_end() == b''
      assert mux.stats()['viewers'] == 0

  @pytest.mark.asyncio
  async def test_client_that_never_sends_a_request_is_dropped(self):
    async with _running(request_timeout_seconds=0.05) as (server, mux, _camera):
      client = await _Client.connect(server.port)
      assert await client.read_to_end() == b''
      assert mux.stats()['viewers'] == 0


# ------------------------------------------------------------------
# Shutdown
# ------------------------------------------------------------------


class TestStop:
  @pytest.mark.asyncio
  async def test_stop_disconnects_viewers_promptly(self):
    async with _running() as (server, mux, _camera):
      client = await _Client.connect(server.port, _get())
      await client.read_head()
      await client.read_frames(1)
      async with asyncio.timeout(1):
        await server.stop()
      await client.read_to_end()  # reaches the end instead of hanging
      await wait_until(lambda: mux.stats()['viewers'] == 0, message='viewer left')

  @pytest.mark.asyncio
  async def test_mux_stopping_first_ends_the_stream(self):
    async with _running() as (server, mux, _camera):
      client = await _Client.connect(server.port, _get())
      await client.read_head()
      await client.read_frames(1)
      await mux.stop()
      await client.read_to_end()

  @pytest.mark.asyncio
  async def test_stop_twice_is_harmless(self):
    async with _running() as (server, _mux, _camera):
      await server.stop()
      await server.stop()
