'''Tests for the SDCP payload rewrites.'''

from __future__ import annotations

import json

from src.sdcp_rewrite import rewrite_printer_address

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


class TestRewriteMainboardIp:
  def test_rewrites_mainboard_ip(self):
    payload = json.dumps(DISCOVERY_REPLY).encode()
    result = json.loads(rewrite_printer_address(payload, PRINTER_IP, ADVERTISE_IP))
    assert result['Data']['MainboardIP'] == ADVERTISE_IP

  def test_leaves_other_fields_untouched(self):
    payload = json.dumps(DISCOVERY_REPLY).encode()
    result = json.loads(rewrite_printer_address(payload, PRINTER_IP, ADVERTISE_IP))
    assert result['Data']['MainboardID'] == '000000000000000000000000000000'
    assert result['Data']['Name'] == 'Centauri Carbon'

  def test_leaves_embedded_urls_alone(self):
    # The video stream URL embeds the printer address; it must keep
    # pointing at the printer because the proxy does not relay video.
    message = {
      'Data': {
        'MainboardIP': PRINTER_IP,
        'VideoUrl': f'http://{PRINTER_IP}:3031/video',
      },
    }
    payload = json.dumps(message).encode()
    result = json.loads(rewrite_printer_address(payload, PRINTER_IP, ADVERTISE_IP))
    assert result['Data']['MainboardIP'] == ADVERTISE_IP
    assert result['Data']['VideoUrl'] == f'http://{PRINTER_IP}:3031/video'

  def test_rewrites_nested_structures(self):
    message = {
      'printers': [
        {'MainboardIP': PRINTER_IP},
        {'MainboardIP': '192.168.1.99'},
      ],
    }
    payload = json.dumps(message).encode()
    result = json.loads(rewrite_printer_address(payload, PRINTER_IP, ADVERTISE_IP))
    assert result['printers'][0]['MainboardIP'] == ADVERTISE_IP
    assert result['printers'][1]['MainboardIP'] == '192.168.1.99'

  def test_mismatched_value_untouched(self):
    message = {'Data': {'MainboardIP': '10.0.0.9'}}
    payload = json.dumps(message).encode()
    assert rewrite_printer_address(payload, PRINTER_IP, ADVERTISE_IP) == payload

  def test_non_json_passthrough(self):
    payload = b'M99999'
    assert rewrite_printer_address(payload, PRINTER_IP, ADVERTISE_IP) == payload

  def test_invalid_utf8_passthrough(self):
    payload = b'\xff\xfe\x00'
    assert rewrite_printer_address(payload, PRINTER_IP, ADVERTISE_IP) == payload
