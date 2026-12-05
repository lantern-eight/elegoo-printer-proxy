'''Tests for the CC1 WebSocket + upload proxy.

Covers request routing, upload capture with multipart form parsing,
session lifecycle, and WebSocket relay wiring.
'''

from __future__ import annotations

import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from src.cc1_upload import CC1UploadSession, parse_multipart_bytes
from src.config import Config
from src.storage import GCodeStorage
from src.ws_proxy import WSProxy
from tests.conftest import build_cc1_multipart as _build_multipart
from tests.conftest import make_config, make_gcode, mock_aiohttp_client

# ------------------------------------------------------------------
# Helpers
# ------------------------------------------------------------------


def _make_config(tmp_path, **overrides) -> Config:
  return make_config(tmp_path, printer_type='cc1', **overrides)


# ------------------------------------------------------------------
# CC1 upload session lifecycle
# ------------------------------------------------------------------


class TestCC1UploadSession:
  def test_write_first_chunk(self, tmp_path):
    storage = GCodeStorage(str(tmp_path), retention_days=90)
    session = CC1UploadSession('test-uuid', 100, storage)

    session.write_chunk(0, b'A' * 50)
    assert session.bytes_written == 50
    assert not session.complete

  def test_complete_when_all_bytes_written(self, tmp_path):
    storage = GCodeStorage(str(tmp_path), retention_days=90)
    data = make_gcode(input_filename_base='test')
    session = CC1UploadSession('test-uuid', len(data), storage)

    session.write_chunk(0, data)
    assert session.complete

  def test_bytes_written_tracks_high_water_mark(self, tmp_path):
    storage = GCodeStorage(str(tmp_path), retention_days=90)
    session = CC1UploadSession('test-uuid', 1000, storage)

    session.write_chunk(500, b'X' * 100)
    assert session.bytes_written == 600

    session.write_chunk(0, b'Y' * 200)
    assert session.bytes_written == 600

  def test_gap_keeps_session_incomplete_until_filled(self, tmp_path):
    storage = GCodeStorage(str(tmp_path), retention_days=90)
    session = CC1UploadSession('test-uuid', 600, storage)

    session.write_chunk(500, b'Z' * 100)
    assert session.bytes_written == 600  # high-water mark reached total…
    assert not session.complete  # …but bytes 0-499 never arrived

    session.write_chunk(0, b'Y' * 500)
    assert session.complete

  def test_finalize_saves_and_cleans_temp(self, tmp_path):
    storage = GCodeStorage(str(tmp_path), retention_days=90)
    data = make_gcode(input_filename_base='finalized')
    session = CC1UploadSession('test-uuid', len(data), storage)
    session.write_chunk(0, data)

    json_path, metadata = session.finalize()
    assert json_path.exists()
    assert json_path.suffix == '.json'
    assert not storage.temp_path('cc1_test-uuid').exists()

  def test_discard_cleans_temp(self, tmp_path):
    storage = GCodeStorage(str(tmp_path), retention_days=90)
    session = CC1UploadSession('test-uuid', 100, storage)
    session.write_chunk(0, b'X' * 50)

    session.discard()
    assert not storage.temp_path('cc1_test-uuid').exists()

  def test_distinct_uuids_get_distinct_temp_paths(self, tmp_path):
    storage = GCodeStorage(str(tmp_path), retention_days=90)
    uuids = ['ab', 'a/b', 'a.b', '...', '!!!', 'x' * 200]
    paths = {CC1UploadSession(u, 100, storage)._path for u in uuids}
    assert len(paths) == len(uuids)

  def test_clean_uuid_keeps_readable_temp_path(self, tmp_path):
    storage = GCodeStorage(str(tmp_path), retention_days=90)
    session = CC1UploadSession('test-uuid', 100, storage)
    assert session._path == storage.temp_path('cc1_test-uuid')


# ------------------------------------------------------------------
# Multipart parsing
# ------------------------------------------------------------------


class TestMultipartParsing:
  def test_parses_cc1_upload_form(self):
    file_data = b'G28\nG1 X10 Y10\n'
    body, content_type = _build_multipart(
      uuid='abc-123',
      offset=0,
      total_size=len(file_data),
      file_data=file_data,
      filename='test.gcode',
    )

    fields = parse_multipart_bytes(body, content_type)
    assert fields is not None
    assert fields['Uuid'] == 'abc-123'
    assert fields['Offset'] == '0'
    assert fields['TotalSize'] == str(len(file_data))
    assert fields['file_data'] == file_data
    assert fields['filename'] == 'test.gcode'

  def test_returns_none_for_non_multipart(self):
    fields = parse_multipart_bytes(b'plain body', 'application/octet-stream')
    assert fields is None

  def test_returns_none_for_empty_body(self):
    fields = parse_multipart_bytes(b'', 'multipart/form-data; boundary=---xyz')
    assert fields is None


# ------------------------------------------------------------------
# Request routing
# ------------------------------------------------------------------


class TestWSProxyRouting:
  @pytest.mark.asyncio
  async def test_post_upload_intercepted(self, tmp_path):
    config = _make_config(tmp_path)
    storage = GCodeStorage(str(tmp_path), retention_days=90)
    proxy = WSProxy(config, storage)
    proxy._handle_upload = AsyncMock(return_value=web.Response(status=200))
    proxy._handle_ws = AsyncMock(return_value=web.WebSocketResponse())
    proxy._passthrough = AsyncMock(return_value=web.Response(status=200))

    request = MagicMock()
    request.method = 'POST'
    request.path = '/uploadFile/upload'
    request.headers = {}

    await proxy.handle_request(request)
    proxy._handle_upload.assert_called_once()
    proxy._passthrough.assert_not_called()

  @pytest.mark.asyncio
  async def test_websocket_upgrade_intercepted(self, tmp_path):
    config = _make_config(tmp_path)
    storage = GCodeStorage(str(tmp_path), retention_days=90)
    proxy = WSProxy(config, storage)
    proxy._handle_upload = AsyncMock(return_value=web.Response(status=200))
    proxy._handle_ws = AsyncMock(return_value=web.WebSocketResponse())
    proxy._passthrough = AsyncMock(return_value=web.Response(status=200))

    request = MagicMock()
    request.method = 'GET'
    request.path = '/websocket'
    request.headers = {'Upgrade': 'websocket'}

    await proxy.handle_request(request)
    proxy._handle_ws.assert_called_once()
    proxy._handle_upload.assert_not_called()

  @pytest.mark.asyncio
  async def test_other_requests_passthrough(self, tmp_path):
    config = _make_config(tmp_path)
    storage = GCodeStorage(str(tmp_path), retention_days=90)
    proxy = WSProxy(config, storage)
    proxy._handle_upload = AsyncMock(return_value=web.Response(status=200))
    proxy._handle_ws = AsyncMock(return_value=web.WebSocketResponse())
    proxy._passthrough = AsyncMock(return_value=web.Response(status=200))

    request = MagicMock()
    request.method = 'GET'
    request.path = '/status'
    request.headers = {}

    await proxy.handle_request(request)
    proxy._passthrough.assert_called_once()
    proxy._handle_upload.assert_not_called()
    proxy._handle_ws.assert_not_called()


# ------------------------------------------------------------------
# MainboardIP rewrite on port-3030 passthrough responses
# ------------------------------------------------------------------


class TestPassthroughMainboardIPRewrite:
  @pytest.mark.asyncio
  async def test_response_rewritten_when_advertising(self, tmp_path):
    config = _make_config(tmp_path, advertise_ip='192.168.1.200')
    storage = GCodeStorage(str(tmp_path), retention_days=90)
    proxy = WSProxy(config, storage)
    printer_payload = b'{"Data": {"MainboardIP": "192.168.1.100"}}'
    proxy._client = mock_aiohttp_client(body=printer_payload)

    request = MagicMock()
    request.method = 'GET'
    request.path_qs = '/info'
    request.headers = MagicMock()
    request.headers.items.return_value = []
    request.can_read_body = False
    request.read = AsyncMock(return_value=b'')

    response = await proxy._passthrough(request)

    assert response.status == 200
    assert b'192.168.1.200' in response.body
    assert b'192.168.1.100' not in response.body

  @pytest.mark.asyncio
  async def test_response_untouched_without_advertise_ip(self, tmp_path):
    config = _make_config(tmp_path)
    storage = GCodeStorage(str(tmp_path), retention_days=90)
    proxy = WSProxy(config, storage)
    printer_payload = b'{"Data": {"MainboardIP": "192.168.1.100"}}'
    proxy._client = mock_aiohttp_client(body=printer_payload)

    request = MagicMock()
    request.method = 'GET'
    request.path_qs = '/info'
    request.headers = MagicMock()
    request.headers.items.return_value = []
    request.can_read_body = False
    request.read = AsyncMock(return_value=b'')

    response = await proxy._passthrough(request)

    assert response.status == 200
    assert response.body == printer_payload


# ------------------------------------------------------------------
# Stale session cleanup
# ------------------------------------------------------------------


class TestWSProxyStaleCleanup:
  @pytest.mark.asyncio
  async def test_stale_sessions_discarded(self, tmp_path):
    config = _make_config(tmp_path)
    storage = GCodeStorage(str(tmp_path), retention_days=90)
    proxy = WSProxy(config, storage)

    stale = CC1UploadSession('stale-uuid', 1000, storage)
    stale.created = time.monotonic() - 600
    proxy._capture.sessions['stale-uuid'] = stale

    fresh = CC1UploadSession('fresh-uuid', 2000, storage)
    proxy._capture.sessions['fresh-uuid'] = fresh

    removed = await proxy._capture.cleanup_once()

    assert removed == 1
    assert 'stale-uuid' not in proxy._capture.sessions
    assert 'fresh-uuid' in proxy._capture.sessions

  @pytest.mark.asyncio
  async def test_fresh_sessions_survive(self, tmp_path):
    config = _make_config(tmp_path)
    storage = GCodeStorage(str(tmp_path), retention_days=90)
    proxy = WSProxy(config, storage)

    fresh = CC1UploadSession('fresh-uuid', 1000, storage)
    proxy._capture.sessions['fresh-uuid'] = fresh

    removed = await proxy._capture.cleanup_once()

    assert removed == 0
    assert 'fresh-uuid' in proxy._capture.sessions


# ------------------------------------------------------------------
# Proxy lifecycle
# ------------------------------------------------------------------


class TestWSProxyLifecycle:
  @pytest.mark.asyncio
  async def test_stop_discards_all_sessions(self, tmp_path):
    config = _make_config(tmp_path)
    storage = GCodeStorage(str(tmp_path), retention_days=90)
    proxy = WSProxy(config, storage)
    proxy._client = MagicMock()
    proxy._client.close = AsyncMock()
    proxy._runner = MagicMock()
    proxy._runner.cleanup = AsyncMock()

    session_1 = CC1UploadSession('uuid-1', 100, storage)
    session_2 = CC1UploadSession('uuid-2', 200, storage)
    session_1.write_chunk(0, b'A')
    session_2.write_chunk(0, b'B')
    assert storage.temp_path('cc1_uuid-1').exists()
    assert storage.temp_path('cc1_uuid-2').exists()
    proxy._capture.sessions['uuid-1'] = session_1
    proxy._capture.sessions['uuid-2'] = session_2

    await proxy.stop()

    assert len(proxy._capture.sessions) == 0
    assert not storage.temp_path('cc1_uuid-1').exists()
    assert not storage.temp_path('cc1_uuid-2').exists()


# ------------------------------------------------------------------
# Camera sharing: VideoUrl and camera-off rewrites in the relay
# ------------------------------------------------------------------

PRINTER_IP = '192.168.1.100'
ADVERTISE_IP = '192.168.1.200'


def _camera_mux(upstream_open: bool = True):
  '''Stand-in for CameraMux: the relay only asks whether it is in use.'''
  return SimpleNamespace(upstream_open=upstream_open)


def _video_reply() -> str:
  return json.dumps(
    {'Data': {'Cmd': 386, 'Data': {'Ack': 0, 'VideoUrl': f'{PRINTER_IP}:3031/video'}}}
  )


def _video_request(enable: int) -> str:
  return json.dumps({'Data': {'Cmd': 386, 'Data': {'Enable': enable}}})


def _make_ws_proxy(tmp_path, *, camera_mux=None, **config_overrides) -> WSProxy:
  config = _make_config(tmp_path, **config_overrides)
  storage = GCodeStorage(str(tmp_path), retention_days=90)
  return WSProxy(config, storage, camera_mux=camera_mux)


class TestVideoUrlRewrite:
  def test_points_clients_at_the_shared_camera(self, tmp_path):
    proxy = _make_ws_proxy(
      tmp_path, camera_mux=_camera_mux(), advertise_ip=ADVERTISE_IP
    )
    result = json.loads(proxy._rewrite_outbound(_video_reply()))
    assert result['Data']['Data']['VideoUrl'] == f'{ADVERTISE_IP}:8080/video'

  def test_follows_the_camera_port_setting(self, tmp_path):
    proxy = _make_ws_proxy(
      tmp_path,
      camera_mux=_camera_mux(),
      advertise_ip=ADVERTISE_IP,
      camera_port=18080,
    )
    result = json.loads(proxy._rewrite_outbound(_video_reply()))
    assert result['Data']['Data']['VideoUrl'] == f'{ADVERTISE_IP}:18080/video'

  def test_untouched_when_camera_sharing_is_off(self, tmp_path):
    proxy = _make_ws_proxy(tmp_path, advertise_ip=ADVERTISE_IP)
    payload = _video_reply()
    assert proxy._rewrite_outbound(payload) is payload

  def test_untouched_without_an_advertised_address(self, tmp_path):
    # The proxy cannot name itself, so the printer's address has to stand.
    proxy = _make_ws_proxy(tmp_path, camera_mux=_camera_mux())
    payload = _video_reply()
    assert proxy._rewrite_outbound(payload) is payload

  def test_mainboard_ip_is_still_rewritten_alongside(self, tmp_path):
    proxy = _make_ws_proxy(
      tmp_path, camera_mux=_camera_mux(), advertise_ip=ADVERTISE_IP
    )
    payload = json.dumps({'Data': {'MainboardIP': PRINTER_IP}})
    result = json.loads(proxy._rewrite_outbound(payload))
    assert result['Data']['MainboardIP'] == ADVERTISE_IP


class TestCameraOffRewrite:
  def test_camera_off_becomes_camera_on_while_the_camera_is_shared(self, tmp_path):
    proxy = _make_ws_proxy(tmp_path, camera_mux=_camera_mux(upstream_open=True))
    result = json.loads(proxy._rewrite_inbound(_video_request(0)))
    assert result['Data']['Data']['Enable'] == 1

  def test_camera_off_passes_when_nobody_uses_the_shared_camera(self, tmp_path):
    # With the printer connection closed, "off" freezes nobody: let the
    # camera really turn off.
    proxy = _make_ws_proxy(tmp_path, camera_mux=_camera_mux(upstream_open=False))
    payload = _video_request(0)
    assert proxy._rewrite_inbound(payload) is payload

  def test_camera_off_passes_when_camera_sharing_is_off(self, tmp_path):
    proxy = _make_ws_proxy(tmp_path)
    payload = _video_request(0)
    assert proxy._rewrite_inbound(payload) is payload

  def test_camera_on_and_other_frames_pass_untouched(self, tmp_path):
    proxy = _make_ws_proxy(tmp_path, camera_mux=_camera_mux())
    for payload in (_video_request(1), '{"Data": {"Cmd": 0}}', 'ping'):
      assert proxy._rewrite_inbound(payload) is payload

  def test_does_not_need_an_advertised_address(self, tmp_path):
    # Any client behind the proxy can freeze the shared picture, whether
    # or not its own video goes through the proxy.
    proxy = _make_ws_proxy(tmp_path, camera_mux=_camera_mux(), advertise_ip=None)
    result = json.loads(proxy._rewrite_inbound(_video_request(0)))
    assert result['Data']['Data']['Enable'] == 1


class TestRelayEndToEnd:
  '''A real WebSocket client, the relay, and a fake printer WebSocket.'''

  @pytest.mark.asyncio
  async def test_both_rewrites_apply_to_relayed_frames(self, tmp_path):
    received_by_printer: list[str] = []

    async def printer_websocket(request: web.Request) -> web.WebSocketResponse:
      printer_ws = web.WebSocketResponse()
      await printer_ws.prepare(request)
      async for message in printer_ws:
        received_by_printer.append(message.data)
        await printer_ws.send_str(_video_reply())
      return printer_ws

    printer_app = web.Application()
    printer_app.router.add_get('/websocket', printer_websocket)

    proxy = _make_ws_proxy(
      tmp_path, camera_mux=_camera_mux(), advertise_ip=ADVERTISE_IP
    )
    proxy_app = web.Application()
    proxy_app.router.add_route('*', '/{path_info:.*}', proxy.handle_request)

    async with (
      TestServer(printer_app) as printer,
      TestClient(TestServer(proxy_app)) as client,
      aiohttp.ClientSession() as session,
    ):
      proxy._client = session
      proxy._printer_ws_url = str(printer.make_url('/websocket'))

      async with client.ws_connect('/websocket') as slicer_ws:
        await slicer_ws.send_str(_video_request(0))
        reply = json.loads(await slicer_ws.receive_str(timeout=2))

    assert json.loads(received_by_printer[0])['Data']['Data']['Enable'] == 1
    assert reply['Data']['Data']['VideoUrl'] == f'{ADVERTISE_IP}:8080/video'
