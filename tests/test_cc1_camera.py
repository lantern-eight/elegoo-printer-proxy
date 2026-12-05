'''Tests for switching the CC1's camera on.

The fake printer here answers the two things the switch uses: the UDP
discovery probe (for the printer's identity) and the SDCP WebSocket (for
the command itself). Frames are shaped like the ones captured from a real
CC1 on firmware V1.4.49.
'''

from __future__ import annotations

import asyncio
import contextlib
import json

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from src.cc1_camera import CC1CameraSwitch, video_stream_request
from tests.camera_fakes import wait_until

MAINBOARD_ID = '3c4c1a910147017000002c0000000000'
CONNECTION_ID = 'f25273b12b094c5a8b9513a30ca60049'

ACK = 'ack'  # answer the command with Ack 0
REFUSE = 'refuse'  # answer it with a non-zero Ack
SILENT = 'silent'  # never answer it
HANG_UP = 'hang up'  # close the WebSocket without answering

# ------------------------------------------------------------------
# Fake printer
# ------------------------------------------------------------------


class _Discovery(asyncio.DatagramProtocol):
  def __init__(self, printer: FakeCC1) -> None:
    self._printer = printer
    self._transport: asyncio.DatagramTransport | None = None

  def connection_made(self, transport) -> None:
    self._transport = transport

  def datagram_received(self, data: bytes, addr) -> None:
    self._printer.probes.append(data)
    if self._printer.answers_discovery:
      assert self._transport is not None
      self._transport.sendto(self._printer.discovery_reply, addr)


class FakeCC1:
  def __init__(self) -> None:
    self.answers_discovery = True
    self.discovery_reply = json.dumps(
      {
        'Id': CONNECTION_ID,
        'Data': {
          'Name': 'Centauri Carbon',
          'MainboardIP': '127.0.0.1',
          'MainboardID': MAINBOARD_ID,
          'FirmwareVersion': 'V1.4.49',
        },
      }
    ).encode()
    self.behavior = ACK
    self.probes: list[bytes] = []
    self.received: list[dict] = []
    self.websockets_opened = 0
    self.websockets_open = 0
    self._udp: asyncio.DatagramTransport | None = None
    self._http: TestServer | None = None

  @property
  def discovery_port(self) -> int:
    assert self._udp is not None
    return self._udp.get_extra_info('sockname')[1]

  @property
  def websocket_port(self) -> int:
    assert self._http is not None
    return self._http.port

  async def start(self) -> FakeCC1:
    loop = asyncio.get_running_loop()
    self._udp, _ = await loop.create_datagram_endpoint(
      lambda: _Discovery(self), local_addr=('127.0.0.1', 0)
    )
    app = web.Application()
    app.router.add_get('/websocket', self._on_websocket)
    self._http = TestServer(app)
    await self._http.start_server()
    return self

  async def stop(self) -> None:
    assert self._udp is not None
    assert self._http is not None
    self._udp.close()
    await self._http.close()

  async def _on_websocket(self, request: web.Request) -> web.WebSocketResponse:
    websocket = web.WebSocketResponse()
    await websocket.prepare(request)
    self.websockets_opened += 1
    self.websockets_open += 1
    try:
      # A real printer pushes status frames whether or not anyone asked.
      await websocket.send_json(
        {'Status': {'CurrentStatus': [0]}, 'Topic': f'sdcp/status/{MAINBOARD_ID}'}
      )
      await websocket.send_str('not json at all')
      async for message in websocket:
        frame = json.loads(message.data)
        self.received.append(frame)
        if self.behavior == HANG_UP:
          break
        if self.behavior == SILENT:
          continue
        await websocket.send_json(
          {
            'Id': CONNECTION_ID,
            'Data': {
              'Cmd': frame['Data']['Cmd'],
              'Data': {
                'Ack': 0 if self.behavior == ACK else 1,
                'VideoUrl': '127.0.0.1:3031/video',
              },
              'RequestID': frame['Data']['RequestID'],
              'MainboardID': MAINBOARD_ID,
              'TimeStamp': 1765000000,
            },
            'Topic': f'sdcp/response/{MAINBOARD_ID}',
          }
        )
    finally:
      self.websockets_open -= 1
    return websocket


@contextlib.asynccontextmanager
async def _printer_and_switch(**switch_options):
  printer = await FakeCC1().start()
  options = {'timeout_seconds': 0.3}
  options.update(switch_options)
  switch = CC1CameraSwitch(
    '127.0.0.1',
    websocket_port=printer.websocket_port,
    discovery_port=printer.discovery_port,
    **options,
  )
  try:
    yield printer, switch
  finally:
    await printer.stop()


# ------------------------------------------------------------------
# The command frame
# ------------------------------------------------------------------


class TestVideoStreamRequest:
  def test_is_framed_the_way_the_printer_s_clients_frame_it(self):
    frame = video_stream_request(CONNECTION_ID, MAINBOARD_ID, enable=True)
    assert frame['Id'] == CONNECTION_ID
    assert frame['Topic'] == f'sdcp/request/{MAINBOARD_ID}'
    data = frame['Data']
    assert data['Cmd'] == 386
    assert data['Data'] == {'Enable': 1}
    assert data['MainboardID'] == MAINBOARD_ID
    assert data['From'] == 0
    assert isinstance(data['TimeStamp'], int)
    assert len(data['RequestID']) == 16

  def test_off_is_enable_zero(self):
    frame = video_stream_request(CONNECTION_ID, MAINBOARD_ID, enable=False)
    assert frame['Data']['Data'] == {'Enable': 0}

  def test_every_request_has_its_own_id(self):
    first = video_stream_request(CONNECTION_ID, MAINBOARD_ID, enable=True)
    second = video_stream_request(CONNECTION_ID, MAINBOARD_ID, enable=True)
    assert first['Data']['RequestID'] != second['Data']['RequestID']


# ------------------------------------------------------------------
# Switching the camera on
# ------------------------------------------------------------------


class TestSwitchOn:
  @pytest.mark.asyncio
  async def test_sends_one_camera_on_command(self):
    async with _printer_and_switch() as (printer, switch):
      assert await switch.switch_on() is True
      assert printer.probes == [b'M99999']
      assert len(printer.received) == 1
      frame = printer.received[0]
      assert frame['Data']['Cmd'] == 386
      assert frame['Data']['Data'] == {'Enable': 1}
      assert frame['Data']['MainboardID'] == MAINBOARD_ID
      assert frame['Id'] == CONNECTION_ID
      assert frame['Topic'] == f'sdcp/request/{MAINBOARD_ID}'

  @pytest.mark.asyncio
  async def test_gives_the_websocket_back_afterwards(self):
    # The CC1 allows five WebSocket clients; the switch must not keep one.
    async with _printer_and_switch() as (printer, switch):
      await switch.switch_on()
      await wait_until(
        lambda: printer.websockets_open == 0, message='the WebSocket to close'
      )
      assert printer.websockets_opened == 1

  @pytest.mark.asyncio
  async def test_asks_who_the_printer_is_only_once(self):
    async with _printer_and_switch() as (printer, switch):
      assert await switch.switch_on() is True
      assert await switch.switch_on() is True
      assert len(printer.probes) == 1
      assert len(printer.received) == 2

  @pytest.mark.asyncio
  async def test_printer_that_refuses_is_reported(self, caplog):
    async with _printer_and_switch() as (printer, switch):
      printer.behavior = REFUSE
      assert await switch.switch_on() is False
    assert 'Ack 1' in caplog.text

  @pytest.mark.asyncio
  @pytest.mark.parametrize('behavior', [SILENT, HANG_UP])
  async def test_printer_that_does_not_answer_the_command(self, behavior):
    async with _printer_and_switch() as (printer, switch):
      printer.behavior = behavior
      async with asyncio.timeout(2):
        assert await switch.switch_on() is False

  @pytest.mark.asyncio
  async def test_printer_that_does_not_answer_discovery(self):
    async with _printer_and_switch() as (printer, switch):
      printer.answers_discovery = False
      async with asyncio.timeout(2):
        assert await switch.switch_on() is False
      assert printer.websockets_opened == 0
      # It asks again next time: the printer may have been booting.
      printer.answers_discovery = True
      assert await switch.switch_on() is True

  @pytest.mark.asyncio
  async def test_discovery_reply_that_makes_no_sense(self):
    async with _printer_and_switch() as (printer, switch):
      printer.discovery_reply = b'{"Data": {}}'
      assert await switch.switch_on() is False
      printer.discovery_reply = b'not json'
      assert await switch.switch_on() is False
      assert printer.websockets_opened == 0

  @pytest.mark.asyncio
  async def test_printer_that_is_switched_off(self):
    async with _printer_and_switch() as (printer, switch):
      assert await switch.switch_on() is True  # learn who the printer is
    # The fake has stopped: nothing listens on either port now.
    async with asyncio.timeout(2):
      assert await switch.switch_on() is False
