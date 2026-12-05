'''Switching the CC1's camera on.

The CC1's camera can be off, and it shows in two ways (measured on
firmware V1.4.49):

  • After power-on the camera port accepts connections and answers `200`,
    but sends no frames. Once switched on, frames start on the connections
    that are already open.
  • After a client switched it off, the camera port answers `500` with the
    body `camera not ready`, and closes the streams that were open. (A fifth
    viewer gets `500` too, with `too many client`.)

Either way it stays off until a client sends the camera switch over SDCP
(Cmd 386, `Enable: 1`).

The slicer and Home Assistant send that command when someone opens a
camera view. A detector reading the shared stream never does, so after a
power cycle it would wait for a picture until a person happened to look.
The camera mux calls `CC1CameraSwitch.switch_on` when its connection to
the printer stays quiet.

The switch opens its own short WebSocket to the printer for the one
command and closes it again: the CC1 allows five WebSocket clients, and
the proxy should not hold one of them.
'''

from __future__ import annotations

import asyncio
import json
import logging
import secrets
import time

import aiohttp

from .detect import CC1_DISCOVERY_MSG, probe_udp
from .discovery_relay import PRINTER_DISCOVERY_PORT
from .sdcp_rewrite import CMD_VIDEO_STREAM

logger = logging.getLogger(__name__)


def video_stream_request(
  connection_id: str, mainboard_id: str, *, enable: bool
) -> dict:
  '''The SDCP frame that switches the camera on or off.

  Framed as the printer's other clients frame it. `connection_id` and
  `mainboard_id` both come from the printer's discovery reply.
  '''
  return {
    'Id': connection_id,
    'Data': {
      'Cmd': CMD_VIDEO_STREAM,
      'Data': {'Enable': 1 if enable else 0},
      'RequestID': secrets.token_hex(8),
      'MainboardID': mainboard_id,
      'TimeStamp': int(time.time()),
      'From': 0,
    },
    'Topic': f'sdcp/request/{mainboard_id}',
  }


class CC1CameraSwitch:
  def __init__(
    self,
    printer_ip: str,
    *,
    websocket_port: int = 3030,
    discovery_port: int = PRINTER_DISCOVERY_PORT,
    timeout_seconds: float = 5.0,
  ) -> None:
    '''
    timeout_seconds: how long to wait for the discovery reply, and again
      for the printer to accept the WebSocket and answer the command.
    '''
    self._printer_ip = printer_ip
    self._websocket_url = f'ws://{printer_ip}:{websocket_port}/websocket'
    self._discovery_port = discovery_port
    self._timeout_seconds = timeout_seconds
    # (connection id, mainboard id), learned from the first discovery reply.
    self._identity: tuple[str, str] | None = None

  async def switch_on(self) -> bool:
    '''Send the printer one "camera on" command. True if it acknowledged.

    Never raises for a printer that is off, busy or confused: the caller is
    the camera mux, which carries on retrying either way.
    '''
    identity = await self._learn_identity()
    if identity is None:
      return False
    request = video_stream_request(*identity, enable=True)
    try:
      async with asyncio.timeout(self._timeout_seconds):
        ack = await self._send(request)
    except TimeoutError:
      logger.warning('Camera: the printer did not answer the "camera on" command')
      return False
    except (aiohttp.ClientError, OSError) as error:
      logger.warning('Camera: could not send the "camera on" command: %s', error)
      return False
    if ack != 0:
      logger.warning(
        'Camera: the printer did not accept the "camera on" command (Ack %s)', ack
      )
      return False
    logger.info('Camera: the printer acknowledged, its camera is on')
    return True

  async def _learn_identity(self) -> tuple[str, str] | None:
    if self._identity is not None:
      return self._identity
    reply = await probe_udp(
      self._printer_ip, self._discovery_port, CC1_DISCOVERY_MSG, self._timeout_seconds
    )
    if reply is None:
      logger.warning(
        'Camera: cannot switch the camera on, the printer did not answer discovery'
      )
      return None
    try:
      discovery = json.loads(reply)
      connection_id = discovery['Id']
      mainboard_id = discovery['Data']['MainboardID']
    except (ValueError, KeyError, TypeError):
      logger.warning(
        'Camera: cannot switch the camera on, the discovery reply was not understood'
      )
      return None
    self._identity = (str(connection_id), str(mainboard_id))
    return self._identity

  async def _send(self, request: dict) -> object:
    '''Send *request* and return the printer's Ack, or None if it hung up.'''
    request_id = request['Data']['RequestID']
    async with (
      aiohttp.ClientSession() as session,
      session.ws_connect(self._websocket_url) as websocket,
    ):
      await websocket.send_json(request)
      # The printer also pushes status frames here; skip to the answer.
      async for message in websocket:
        if message.type != aiohttp.WSMsgType.TEXT:
          continue
        try:
          data = json.loads(message.data)['Data']
          if data['RequestID'] == request_id:
            return data['Data']['Ack']
        except (ValueError, KeyError, TypeError):
          continue
    return None
