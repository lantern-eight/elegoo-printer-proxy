'''Tests for the CC1 UDP discovery relay.'''

from __future__ import annotations

import asyncio
import json

import pytest

from src.discovery_relay import DiscoveryRelayProtocol

PRINTER_IP = '192.168.1.100'
ADVERTISE_IP = '192.168.1.102'

DISCOVERY_REPLY = {
  'Id': 'abc123',
  'Data': {
    'Name': 'Centauri Carbon',
    'MachineName': 'Centauri Carbon',
    'BrandName': 'ELEGOO',
    'MainboardIP': PRINTER_IP,
    'MainboardID': '000000000000000000000000000000',
    'ProtocolVersion': 'V3.0.0',
    'FirmwareVersion': 'V1.4.46',
  },
}


class _FakePrinterProtocol(asyncio.DatagramProtocol):
  '''Answers any probe with a canned discovery reply.'''

  def __init__(self):
    self.received: list[bytes] = []
    self.transport: asyncio.DatagramTransport | None = None

  def connection_made(self, transport):
    self.transport = transport

  def datagram_received(self, data, addr):
    self.received.append(data)
    assert self.transport is not None
    self.transport.sendto(json.dumps(DISCOVERY_REPLY).encode(), addr)


class _ClientProtocol(asyncio.DatagramProtocol):
  '''Sends one probe and captures the reply.'''

  def __init__(self, future: asyncio.Future):
    self.future = future

  def datagram_received(self, data, addr):
    if not self.future.done():
      self.future.set_result(data)


class TestDiscoveryRelayProtocol:
  @pytest.mark.asyncio
  async def test_relays_and_rewrites(self):
    loop = asyncio.get_running_loop()

    fake_printer = _FakePrinterProtocol()
    printer_transport, _ = await loop.create_datagram_endpoint(
      lambda: fake_printer, local_addr=('127.0.0.1', 0)
    )
    printer_addr = printer_transport.get_extra_info('sockname')

    relay_transport, _ = await loop.create_datagram_endpoint(
      lambda: DiscoveryRelayProtocol(
        printer_addr=printer_addr,
        printer_ip=PRINTER_IP,
        advertise_ip=ADVERTISE_IP,
      ),
      local_addr=('127.0.0.1', 0),
    )
    relay_addr = relay_transport.get_extra_info('sockname')

    reply_future: asyncio.Future[bytes] = loop.create_future()
    client_transport, _ = await loop.create_datagram_endpoint(
      lambda: _ClientProtocol(reply_future),
      remote_addr=relay_addr,
    )

    try:
      client_transport.sendto(b'M99999')
      reply = await asyncio.wait_for(reply_future, timeout=3)
    finally:
      client_transport.close()
      relay_transport.close()
      printer_transport.close()

    assert fake_printer.received == [b'M99999']
    parsed = json.loads(reply)
    assert parsed['Data']['MainboardIP'] == ADVERTISE_IP
    assert parsed['Data']['FirmwareVersion'] == 'V1.4.46'
