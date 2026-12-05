'''Tests for passing printer responses through to clients.

Small responses are held in memory so MainboardIP can be rewritten.
Large ones (G-code downloads, time-lapse videos) are streamed: Home
Assistant reads whole G-code files back through the CC1 proxy, and
holding one in memory per request would be a quick way to run out.

Real sockets on both sides: a fake printer serving a large file, the
proxy under test, and a client.
'''

from __future__ import annotations

import contextlib
import os

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from src.http_proxy import STREAM_RESPONSE_BYTES, HTTPProxy
from src.storage import GCodeStorage
from src.ws_proxy import WSProxy
from tests.conftest import make_config

PRINTER_IP = '192.168.1.100'
ADVERTISE_IP = '192.168.1.200'

BIG_FILE = os.urandom(STREAM_RESPONSE_BYTES * 3 + 12345)
SMALL_JSON = b'{"Data": {"MainboardIP": "192.168.1.100"}}'

# ------------------------------------------------------------------
# Fake printer
# ------------------------------------------------------------------


async def _serve_file(request: web.Request) -> web.Response:
  '''Serve BIG_FILE with Range support, the way the CC1 serves /local/<name>.'''
  byte_range = request.http_range
  if byte_range.start is None and byte_range.stop is None:
    return web.Response(body=BIG_FILE, content_type='application/octet-stream')
  start, stop, _ = byte_range.indices(len(BIG_FILE))
  return web.Response(
    status=206,
    body=BIG_FILE[start:stop],
    content_type='application/octet-stream',
    headers={'Content-Range': f'bytes {start}-{stop - 1}/{len(BIG_FILE)}'},
  )


async def _serve_info(_request: web.Request) -> web.Response:
  return web.Response(body=SMALL_JSON, content_type='application/json')


async def _serve_cut_short(request: web.Request) -> web.StreamResponse:
  '''Promise a large file, send part of it, then drop the connection.'''
  response = web.StreamResponse(headers={'Content-Length': str(len(BIG_FILE))})
  await response.prepare(request)
  await response.write(BIG_FILE[:100_000])
  request.transport.abort()
  return response


def _printer_app() -> web.Application:
  app = web.Application()
  app.router.add_get('/local/big.gcode', _serve_file)
  app.router.add_get('/info', _serve_info)
  app.router.add_get('/cut-short', _serve_cut_short)
  return app


# ------------------------------------------------------------------
# Proxies under test
# ------------------------------------------------------------------


def _ws_proxy(tmp_path, printer_url: str, session, **config_overrides):
  config = make_config(tmp_path, printer_type='cc1', **config_overrides)
  proxy = WSProxy(config, GCodeStorage(str(tmp_path), retention_days=90))
  proxy._client = session
  proxy._printer_http_url = printer_url
  return proxy


def _http_proxy(tmp_path, printer_url: str, session, **config_overrides):
  config = make_config(tmp_path, **config_overrides)
  proxy = HTTPProxy(config, GCodeStorage(str(tmp_path), retention_days=90))
  proxy._client = session
  proxy._printer = printer_url
  return proxy


@contextlib.asynccontextmanager
async def _proxied(tmp_path, make_proxy, **config_overrides):
  '''A client talking to a proxy that forwards to the fake printer.'''
  async with (
    TestServer(_printer_app()) as printer,
    aiohttp.ClientSession() as session,
  ):
    proxy = make_proxy(
      tmp_path, str(printer.make_url('')).rstrip('/'), session, **config_overrides
    )
    app = web.Application()
    app.router.add_route('*', '/{path_info:.*}', proxy.handle_request)
    async with TestClient(TestServer(app)) as client:
      yield client


async def _body(response: aiohttp.ClientResponse) -> bytes:
  '''Read a response without ClientResponse.read(), which tests may disable.'''
  chunks = [chunk async for chunk in response.content.iter_chunked(65536)]
  return b''.join(chunks)


@pytest.fixture
def no_buffering(monkeypatch):
  '''Make any attempt to hold a whole printer response in memory fail.'''

  async def refuse(_self):
    raise AssertionError('the proxy buffered a response it should have streamed')

  monkeypatch.setattr(aiohttp.ClientResponse, 'read', refuse)


BOTH_PROXIES = pytest.mark.parametrize(
  'make_proxy', [_ws_proxy, _http_proxy], ids=['port-3030', 'port-80']
)

# ------------------------------------------------------------------
# Tests
# ------------------------------------------------------------------


class TestLargeResponses:
  @BOTH_PROXIES
  @pytest.mark.asyncio
  async def test_large_download_is_streamed_whole(
    self, tmp_path, make_proxy, no_buffering
  ):
    async with _proxied(tmp_path, make_proxy) as client:
      response = await client.get('/local/big.gcode')
      assert response.status == 200
      assert response.headers['Content-Length'] == str(len(BIG_FILE))
      assert await _body(response) == BIG_FILE

  @BOTH_PROXIES
  @pytest.mark.asyncio
  async def test_large_range_request_keeps_its_status_and_range(
    self, tmp_path, make_proxy, no_buffering
  ):
    # Home Assistant reads the tail of a G-code file this way.
    start = 4096
    async with _proxied(tmp_path, make_proxy) as client:
      response = await client.get(
        '/local/big.gcode', headers={'Range': f'bytes={start}-'}
      )
      assert response.status == 206
      assert response.headers['Content-Range'] == (
        f'bytes {start}-{len(BIG_FILE) - 1}/{len(BIG_FILE)}'
      )
      assert await _body(response) == BIG_FILE[start:]

  @pytest.mark.asyncio
  async def test_small_range_request_is_still_exact(self, tmp_path):
    async with _proxied(tmp_path, _ws_proxy) as client:
      response = await client.get('/local/big.gcode', headers={'Range': 'bytes=0-4095'})
      assert response.status == 206
      assert response.headers['Content-Range'] == f'bytes 0-4095/{len(BIG_FILE)}'
      assert await response.read() == BIG_FILE[:4096]

  @pytest.mark.asyncio
  async def test_head_of_a_large_file_reports_its_size(self, tmp_path, no_buffering):
    async with _proxied(tmp_path, _ws_proxy) as client:
      response = await client.head('/local/big.gcode')
      assert response.status == 200
      assert response.headers['Content-Length'] == str(len(BIG_FILE))
      assert await _body(response) == b''

  @pytest.mark.asyncio
  async def test_printer_dropping_mid_download_is_not_passed_off_as_complete(
    self, tmp_path
  ):
    async with _proxied(tmp_path, _ws_proxy) as client:
      response = await client.get('/cut-short')
      with pytest.raises(aiohttp.ClientPayloadError):
        await _body(response)


class TestSmallResponses:
  @BOTH_PROXIES
  @pytest.mark.asyncio
  async def test_mainboard_ip_is_still_rewritten(self, tmp_path, make_proxy):
    async with _proxied(tmp_path, make_proxy, advertise_ip=ADVERTISE_IP) as client:
      response = await client.get('/info')
      assert response.status == 200
      body = await response.read()
      assert ADVERTISE_IP.encode() in body
      assert PRINTER_IP.encode() not in body
      assert response.headers['Content-Length'] == str(len(body))

  @BOTH_PROXIES
  @pytest.mark.asyncio
  async def test_untouched_without_an_advertised_address(self, tmp_path, make_proxy):
    async with _proxied(tmp_path, make_proxy) as client:
      response = await client.get('/info')
      assert await response.read() == SMALL_JSON

  @BOTH_PROXIES
  @pytest.mark.asyncio
  async def test_printer_error_status_is_passed_on(self, tmp_path, make_proxy):
    async with _proxied(tmp_path, make_proxy) as client:
      response = await client.get('/no-such-page')
      assert response.status == 404


class TestUnreachablePrinter:
  @BOTH_PROXIES
  @pytest.mark.asyncio
  async def test_502_when_the_printer_is_unreachable(self, tmp_path, make_proxy):
    async with aiohttp.ClientSession() as session:
      proxy = make_proxy(tmp_path, 'http://127.0.0.1:1', session)
      app = web.Application()
      app.router.add_route('*', '/{path_info:.*}', proxy.handle_request)
      async with TestClient(TestServer(app)) as client:
        response = await client.get('/info')
        assert response.status == 502
        assert (await response.json())['error'] == 'printer_unreachable'
