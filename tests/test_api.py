'''Tests for the REST API: filament lookup, latest metadata, health check.

Uses aiohttp test client against a real app with a real storage backend
(pytest tmp_path).  No mocks needed — the API is thin handlers over storage.
'''

from __future__ import annotations

import contextlib
from zoneinfo import ZoneInfo

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from src.api import API
from src.camera_mux import CameraMux
from src.config import Config
from src.storage import GCodeStorage
from tests.camera_fakes import SILENT, FakePrinterCamera, jpeg_number
from tests.conftest import make_gcode

_UTC = ZoneInfo('UTC')


def _make_config(printer_ip='192.168.1.100') -> Config:
  config = Config.__new__(Config)
  object.__setattr__(config, 'printer_ip', printer_ip)
  return config


def _make_app(
  storage: GCodeStorage,
  config: Config | None = None,
  printer_type: str | None = None,
  camera_mux: CameraMux | None = None,
) -> web.Application:
  app = web.Application()
  api = API(storage, config=config, printer_type=printer_type, camera_mux=camera_mux)
  api.register_routes(app)
  return app


@contextlib.asynccontextmanager
async def _camera_client(storage: GCodeStorage, camera: FakePrinterCamera):
  '''An API client backed by a running mux and fake printer camera.'''
  await camera.start()
  mux = CameraMux(camera.url, idle_close_seconds=0.2, silence_seconds=30)
  await mux.start()
  try:
    async with TestClient(TestServer(_make_app(storage, camera_mux=mux))) as client:
      yield client, mux
  finally:
    await mux.stop()
    await camera.stop()


@pytest.fixture
def api_storage(tmp_path):
  return GCodeStorage(
    str(tmp_path / 'gcode'),
    retention_days=90,
    store_gcode=False,
    tz=_UTC,
  )


# ===================================================================
# GET /api/health
# ===================================================================


class TestHealth:
  @pytest.mark.asyncio
  async def test_returns_ok(self, api_storage):
    app = _make_app(api_storage)
    async with TestClient(TestServer(app)) as client:
      response = await client.get('/api/health')
      assert response.status == 200
      body = await response.json()
      assert body['status'] == 'ok'

  @pytest.mark.asyncio
  async def test_includes_printer_info(self, api_storage):
    config = _make_config(printer_ip='192.168.1.100')
    app = _make_app(api_storage, config=config, printer_type='cc2')
    async with TestClient(TestServer(app)) as client:
      response = await client.get('/api/health')
      assert response.status == 200
      body = await response.json()
      assert body['printer_ip'] == '192.168.1.100'
      assert body['printer_type'] == 'cc2'

  @pytest.mark.asyncio
  async def test_backwards_compatible_without_config(self, api_storage):
    app = _make_app(api_storage)
    async with TestClient(TestServer(app)) as client:
      response = await client.get('/api/health')
      body = await response.json()
      assert 'printer_ip' not in body
      assert 'printer_type' not in body


class TestHealthCamera:
  @pytest.mark.asyncio
  async def test_reports_sharing_off_without_a_mux(self, api_storage):
    app = _make_app(api_storage)
    async with TestClient(TestServer(app)) as client:
      body = await (await client.get('/api/health')).json()
      assert body['camera'] == {'sharing': False}

  @pytest.mark.asyncio
  async def test_reports_an_idle_camera(self, api_storage):
    async with _camera_client(api_storage, FakePrinterCamera()) as (client, _mux):
      body = await (await client.get('/api/health')).json()
      assert body['status'] == 'ok'
      assert body['camera'] == {
        'sharing': True,
        'state': 'idle',
        'viewers': 0,
        'frames': 0,
        'reconnects': 0,
        'last_frame_age_seconds': None,
      }

  @pytest.mark.asyncio
  async def test_reports_viewers_while_streaming(self, api_storage):
    async with _camera_client(api_storage, FakePrinterCamera()) as (client, mux):
      async with mux.viewer() as viewer:
        await viewer.next_frame()
        body = await (await client.get('/api/health')).json()
      assert body['camera']['state'] == 'streaming'
      assert body['camera']['viewers'] == 1
      assert body['camera']['frames'] >= 1


# ===================================================================
# GET /api/camera/snapshot
# ===================================================================


class TestCameraSnapshot:
  @pytest.mark.asyncio
  async def test_returns_the_latest_frame_as_a_jpeg(self, api_storage):
    async with _camera_client(api_storage, FakePrinterCamera()) as (client, _mux):
      response = await client.get('/api/camera/snapshot')
      assert response.status == 200
      assert response.content_type == 'image/jpeg'
      assert response.headers['Cache-Control'] == 'no-store'
      assert jpeg_number(await response.read()) >= 1

  @pytest.mark.asyncio
  async def test_polling_uses_one_printer_connection(self, api_storage):
    camera = FakePrinterCamera()
    async with _camera_client(api_storage, camera) as (client, _mux):
      for _ in range(4):
        response = await client.get('/api/camera/snapshot')
        assert response.status == 200
      assert camera.connections_opened == 1

  @pytest.mark.asyncio
  async def test_503_when_the_printer_sends_no_picture(self, api_storage):
    camera = FakePrinterCamera(behavior=SILENT)
    async with _camera_client(api_storage, camera) as (client, _mux):
      response = await client.get('/api/camera/snapshot', params={'wait': '0.1'})
      assert response.status == 503
      assert (await response.json())['error'] == 'no_camera_frame'

  @pytest.mark.asyncio
  async def test_404_when_sharing_is_off(self, api_storage):
    app = _make_app(api_storage)
    async with TestClient(TestServer(app)) as client:
      response = await client.get('/api/camera/snapshot')
      assert response.status == 404
      assert (await response.json())['error'] == 'camera_sharing_off'

  @pytest.mark.asyncio
  @pytest.mark.parametrize('wait', ['soon', '-1', '0', '31', 'nan'])
  async def test_400_for_an_unusable_wait(self, api_storage, wait):
    async with _camera_client(api_storage, FakePrinterCamera()) as (client, _mux):
      response = await client.get('/api/camera/snapshot', params={'wait': wait})
      assert response.status == 400

  @pytest.mark.asyncio
  async def test_503_when_too_many_viewers(self, api_storage):
    camera = FakePrinterCamera()
    await camera.start()
    mux = CameraMux(camera.url, max_viewers=1)
    await mux.start()
    try:
      app = _make_app(api_storage, camera_mux=mux)
      async with TestClient(TestServer(app)) as client, mux.viewer():
        response = await client.get('/api/camera/snapshot')
        assert response.status == 503
        assert (await response.json())['error'] == 'too_many_viewers'
    finally:
      await mux.stop()
      await camera.stop()

  @pytest.mark.asyncio
  async def test_503_while_shutting_down(self, api_storage):
    async with _camera_client(api_storage, FakePrinterCamera()) as (client, mux):
      await mux.stop()
      response = await client.get('/api/camera/snapshot')
      assert response.status == 503


# ===================================================================
# GET /api/filament?filename=...
# ===================================================================


class TestFilamentLookup:
  @pytest.mark.asyncio
  async def test_returns_metadata_for_known_file(self, api_storage):
    data = make_gcode(
      input_filename_base='benchy',
      total_grams=2.76,
      per_slot_grams='0.0, 0.0, 0.0, 2.76',
    )
    api_storage.save_gcode(data)

    app = _make_app(api_storage)
    async with TestClient(TestServer(app)) as client:
      response = await client.get('/api/filament', params={'filename': 'benchy.gcode'})
      assert response.status == 200
      body = await response.json()
      assert body['filename'] == 'benchy.gcode'
      assert body['filament']['total_grams'] == pytest.approx(2.76)
      assert body['filament']['per_slot_grams'] == pytest.approx([0.0, 0.0, 0.0, 2.76])

  @pytest.mark.asyncio
  async def test_returns_404_for_unknown_file(self, api_storage):
    app = _make_app(api_storage)
    async with TestClient(TestServer(app)) as client:
      response = await client.get(
        '/api/filament', params={'filename': 'nonexistent.gcode'}
      )
      assert response.status == 404
      body = await response.json()
      assert 'error' in body

  @pytest.mark.asyncio
  async def test_returns_400_when_filename_missing(self, api_storage):
    app = _make_app(api_storage)
    async with TestClient(TestServer(app)) as client:
      response = await client.get('/api/filament')
      assert response.status == 400
      body = await response.json()
      assert 'error' in body


# ===================================================================
# GET /api/filament/latest
# ===================================================================


class TestFilamentLatest:
  @pytest.mark.asyncio
  async def test_returns_most_recent(self, api_storage):
    data_old = make_gcode(input_filename_base='first', total_grams=1.0)
    api_storage.save_gcode(data_old)

    data_new = make_gcode(input_filename_base='second', total_grams=5.0)
    api_storage.save_gcode(data_new)

    app = _make_app(api_storage)
    async with TestClient(TestServer(app)) as client:
      response = await client.get('/api/filament/latest')
      assert response.status == 200
      body = await response.json()
      assert body['filament']['total_grams'] == pytest.approx(5.0)

  @pytest.mark.asyncio
  async def test_returns_404_on_empty_archive(self, api_storage):
    app = _make_app(api_storage)
    async with TestClient(TestServer(app)) as client:
      response = await client.get('/api/filament/latest')
      assert response.status == 404
      body = await response.json()
      assert 'error' in body
