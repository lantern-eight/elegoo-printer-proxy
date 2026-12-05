'''Elegoo Printer Proxy: entry point.

Starts different services based on printer type:

CC2 (Centauri Carbon 2):
  • HTTP reverse-proxy   (:80)   - intercepts PUT /upload, saves G-code copy
  • MQTT TCP relay        (:1883) - transparent pass-through
  • MQTT-WS TCP relay     (:9001) - transparent pass-through (WebSocket)
  • Camera sharing        (:8080) - every viewer shares one printer connection

CC1 (Centauri Carbon):
  • HTTP reverse-proxy   (:80)   - passthrough + REST API
  • WS+HTTP proxy        (:3030) - WebSocket relay + POST upload capture
  • Camera sharing        (:8080) - every viewer shares one printer connection
  • UDP discovery relay   (:3000) - answers probes with the proxy's address

With CAMERA_SHARING=false the camera port is a plain TCP pass-through to
the printer's :8080 instead, as it was before camera sharing existed.

Also exposes a REST API on port 80 (GET /api/filament, /api/health,
/api/camera/snapshot).
'''

from __future__ import annotations

import asyncio
import contextlib
import logging
import signal

from aiohttp import web

from .api import API
from .camera_mux import CameraMux, printer_camera_url
from .camera_server import CameraServer
from .cc1_camera import CC1CameraSwitch
from .config import Config
from .http_proxy import HTTPProxy
from .storage import GCodeStorage
from .tcp_proxy import start_tcp_proxy

logger = logging.getLogger('elegoo_proxy')


def _setup_logging(level: str) -> None:
  logging.basicConfig(
    level=getattr(logging, level.upper(), logging.INFO),
    format='%(asctime)s [%(levelname)s] %(name)s: %(message)s',
    datefmt='%Y-%m-%d %H:%M:%S',
  )


def create_camera_mux(config: Config, printer_type: str) -> CameraMux | None:
  '''The shared camera for this printer, or None when sharing is turned off.'''
  if not config.camera_sharing:
    return None
  wake_camera = None
  if printer_type == 'cc1':
    # The CC1's camera is off after power-on until a client switches it on.
    wake_camera = CC1CameraSwitch(
      config.printer_ip or '', websocket_port=config.ws_port
    ).switch_on
  return CameraMux(
    printer_camera_url(printer_type, config.printer_ip or ''),
    idle_close_seconds=config.camera_idle_close,
    wake_camera=wake_camera,
  )


async def _run() -> None:
  config = Config()
  _setup_logging(config.log_level)

  if not config.printer_ip or not config.printer_ip.strip():
    raise SystemExit(
      'PRINTER_IP is required but not set. '
      "Set the PRINTER_IP environment variable to your printer's IP address."
    )

  printer_type = config.printer_type
  if printer_type == 'auto':
    from .detect import detect_printer_type

    delays = [5, 10, 20]
    for attempt, delay in enumerate(delays, 1):
      try:
        printer_type = await detect_printer_type(config.printer_ip)
        logger.info('Auto-detected printer type: %s', printer_type)
        break
      except RuntimeError:
        logger.warning(
          'Auto-detect attempt %d/%d failed, retrying in %ds…',
          attempt,
          len(delays),
          delay,
        )
        await asyncio.sleep(delay)
    else:
      printer_type = await detect_printer_type(config.printer_ip)

  logger.info('Elegoo Printer Proxy starting')
  logger.info('  Printer IP   : %s', config.printer_ip)
  logger.info('  Printer type : %s', printer_type)
  logger.info('  G-code dir   : %s', config.gcode_dir)
  logger.info('  Retention    : %d days', config.retention_days)
  logger.info('  Timezone     : %s', config.gcode_timezone.key)
  logger.info('  Store gcode  : %s', config.store_gcode)

  storage = GCodeStorage(
    config.gcode_dir,
    config.retention_days,
    store_gcode=config.store_gcode,
    tz=config.gcode_timezone,
  )

  removed = storage.cleanup_old_files()
  if removed:
    logger.info('Startup cleanup removed %d expired file(s)', removed)

  # --- HTTP proxy (port 80: smart for CC2, passthrough for CC1) + API ---
  http_proxy = HTTPProxy(config, storage)
  await http_proxy.start()

  camera_mux = create_camera_mux(config, printer_type)
  if camera_mux is not None:
    await camera_mux.start()

  app = web.Application(client_max_size=config.max_body_size)
  api = API(storage, config, printer_type, camera_mux=camera_mux)
  api.register_routes(app)
  app.router.add_route('*', '/{path_info:.*}', http_proxy.handle_request)

  runner = web.AppRunner(app, access_log=None)
  await runner.setup()
  site = web.TCPSite(runner, '0.0.0.0', config.http_port)
  await site.start()
  logger.info('HTTP proxy listening on :%d', config.http_port)

  # --- Type-specific services ---
  servers = []
  ws_proxy = None
  discovery_transport = None
  background_tasks = [
    asyncio.create_task(storage.periodic_cleanup()),
    asyncio.create_task(http_proxy.cleanup_stale_sessions()),
  ]

  # --- Camera (both printer types listen on the same port) ---
  camera_server = None
  if camera_mux is not None:
    camera_server = CameraServer(camera_mux, config.camera_port)
    await camera_server.start()
    logger.info(
      'Camera sharing on: viewers of :%d share one connection to %s '
      '(set CAMERA_SHARING=false for the plain pass-through)',
      config.camera_port,
      camera_mux.upstream_url,
    )
  else:
    servers.append(
      await start_tcp_proxy(config.camera_port, config.printer_ip, 8080, 'Camera')
    )

  if printer_type == 'cc2':
    servers.append(
      await start_tcp_proxy(config.mqtt_port, config.printer_ip, 1883, 'MQTT')
    )
    servers.append(
      await start_tcp_proxy(config.mqtt_ws_port, config.printer_ip, 9001, 'MQTT-WS')
    )

  elif printer_type == 'cc1':
    from .ws_proxy import WSProxy

    ws_proxy = WSProxy(config, storage, camera_mux=camera_mux)
    await ws_proxy.start()
    background_tasks.append(asyncio.create_task(ws_proxy.cleanup_stale_sessions()))
    if config.advertise_ip:
      from .discovery_relay import start_discovery_relay

      discovery_transport = await start_discovery_relay(config)
      if camera_mux is not None:
        logger.info(
          'Clients are sent to %s:%d/video for the camera. If the camera '
          'stays blank, check that port %d is published for this container.',
          config.advertise_ip,
          config.camera_port,
          config.camera_port,
        )
    else:
      logger.warning(
        'ADVERTISE_IP not set! Discovery relay disabled. The slicer will '
        'learn the real printer address and upload directly, bypassing '
        'gcode capture by the proxy. Clients will also fetch the camera '
        'straight from the printer instead of the shared stream.'
      )

  logger.info(
    'All services started — proxying %s to %s, API at /api/',
    printer_type.upper(),
    config.printer_ip,
  )

  # --- wait for shutdown signal ---
  stop = asyncio.Event()
  loop = asyncio.get_running_loop()
  for sig in (signal.SIGTERM, signal.SIGINT):
    loop.add_signal_handler(sig, stop.set)
  await stop.wait()

  # --- teardown ---
  logger.info('Shutting down…')
  for task in background_tasks:
    task.cancel()
  for server in servers:
    server.close()
  if camera_server is not None:
    await camera_server.stop()
  if camera_mux is not None:
    await camera_mux.stop()
  if discovery_transport:
    discovery_transport.close()
  if ws_proxy:
    await ws_proxy.stop()
  await asyncio.gather(
    *[server.wait_closed() for server in servers],
    *background_tasks,
    return_exceptions=True,
  )
  # Stop accepting/draining port-80 requests before tearing down the proxy:
  # stop() closes the shared HTTP client and discards upload sessions, which
  # must not happen beneath handlers that are still running.
  await runner.cleanup()
  await http_proxy.stop()
  logger.info('Shutdown complete')


def main() -> None:
  with contextlib.suppress(KeyboardInterrupt):
    asyncio.run(_run())


if __name__ == '__main__':
  main()
