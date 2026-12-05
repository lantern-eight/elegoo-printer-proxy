'''REST API: captured G-code metadata, camera snapshots, health.

Endpoints:
  GET /api/filament?filename=CC2_benchy.gcode  → JSON metadata
  GET /api/filament/latest                     → most recent capture
  GET /api/camera/snapshot                     → the newest camera frame (JPEG)
  GET /api/health                              → {"status": "ok", ...}
'''

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from aiohttp import web

from .camera_mux import CameraMux, CameraMuxStoppedError, TooManyViewersError
from .storage import GCodeStorage

if TYPE_CHECKING:
  from .config import Config

logger = logging.getLogger(__name__)

# How long a snapshot request waits for a frame: the default, and the most
# a caller may ask for with ?wait=<seconds>.
_SNAPSHOT_WAIT_SECONDS = 5.0
_SNAPSHOT_MAX_WAIT_SECONDS = 30.0


class API:
  def __init__(
    self,
    storage: GCodeStorage,
    config: Config | None = None,
    printer_type: str | None = None,
    camera_mux: CameraMux | None = None,
  ) -> None:
    '''
    camera_mux: the shared camera, or None when camera sharing is off.
    '''
    self._storage = storage
    self._config = config
    self._printer_type = printer_type
    self._camera_mux = camera_mux

  def register_routes(self, app: web.Application) -> None:
    '''Add API routes.  Call *before* the catch-all proxy route.'''
    app.router.add_get('/api/health', self._handle_health)
    app.router.add_get('/api/camera/snapshot', self._handle_camera_snapshot)
    app.router.add_get('/api/filament/latest', self._handle_filament_latest)
    app.router.add_get('/api/filament', self._handle_filament)

  # ------------------------------------------------------------------
  # Handlers
  # ------------------------------------------------------------------

  async def _handle_health(self, _request: web.Request) -> web.Response:
    response = {'status': 'ok'}
    if self._config and self._config.printer_ip:
      response['printer_ip'] = self._config.printer_ip
    if self._printer_type:
      response['printer_type'] = self._printer_type
    if self._camera_mux is None:
      response['camera'] = {'sharing': False}
    else:
      response['camera'] = {'sharing': True, **self._camera_mux.stats()}
    return web.json_response(response)

  async def _handle_camera_snapshot(self, request: web.Request) -> web.Response:
    '''The newest camera frame as a JPEG, taken from the shared stream.

    Made for detectors and notifications: polling this costs the printer
    nothing beyond the one connection the mux already holds. `?wait=`
    sets how many seconds to wait for a frame (default 5, at most 30).
    '''
    if self._camera_mux is None:
      return web.json_response({'error': 'camera_sharing_off'}, status=404)

    wait_seconds = _SNAPSHOT_WAIT_SECONDS
    if 'wait' in request.query:
      try:
        wait_seconds = float(request.query['wait'])
      except ValueError:
        wait_seconds = -1.0
      if not 0 < wait_seconds <= _SNAPSHOT_MAX_WAIT_SECONDS:
        return web.json_response(
          {
            'error': (
              'wait must be a number of seconds, above 0 and at most '
              f'{_SNAPSHOT_MAX_WAIT_SECONDS:g}'
            )
          },
          status=400,
        )

    try:
      frame = await self._camera_mux.latest_frame(wait_seconds)
    except TooManyViewersError:
      return web.json_response({'error': 'too_many_viewers'}, status=503)
    except CameraMuxStoppedError:
      return web.json_response({'error': 'camera_sharing_stopped'}, status=503)
    if frame is None:
      return web.json_response({'error': 'no_camera_frame'}, status=503)
    return web.Response(
      body=frame.jpeg,
      content_type='image/jpeg',
      headers={'Cache-Control': 'no-store'},
    )

  async def _handle_filament(self, request: web.Request) -> web.Response:
    filename = request.query.get('filename')
    if not filename:
      return web.json_response(
        {'error': 'missing required query parameter: filename'},
        status=400,
      )

    metadata = self._storage.find_metadata(filename)
    if metadata is None:
      return web.json_response(
        {'error': f'no metadata found for filename: {filename}'},
        status=404,
      )
    return web.json_response(metadata)

  async def _handle_filament_latest(self, _request: web.Request) -> web.Response:
    metadata = self._storage.get_latest_metadata()
    if metadata is None:
      return web.json_response(
        {'error': 'no metadata available'},
        status=404,
      )
    return web.json_response(metadata)
