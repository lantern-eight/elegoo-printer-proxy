'''Tests for the SDCP payload rewrites.'''

from __future__ import annotations

import json

import pytest

from src.sdcp_rewrite import (
  keep_video_enabled_str,
  rewrite_printer_address,
  rewrite_printer_address_str,
)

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

  def test_leaves_the_video_url_alone_without_a_camera_port(self):
    # With camera sharing off the proxy does not serve video, so the
    # stream URL must keep pointing at the printer.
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


CAMERA_PORT = 8080


def _video_reply(video_url) -> str:
  '''A cmd 386 reply as the CC1 sends it over the WebSocket.'''
  return json.dumps(
    {
      'Id': 'abc123',
      'Data': {
        'Cmd': 386,
        'Data': {'Ack': 0, 'VideoUrl': video_url},
        'RequestID': 'req-1',
        'MainboardID': '000000000000000000000000000000',
        'TimeStamp': 1700000000,
      },
      'Topic': 'sdcp/response/000000000000000000000000000000',
    }
  )


def _rewritten_video_url(payload: str) -> object:
  result = rewrite_printer_address_str(
    payload, PRINTER_IP, ADVERTISE_IP, camera_port=CAMERA_PORT
  )
  return json.loads(result)['Data']['Data']['VideoUrl']


class TestRewriteVideoUrl:
  def test_points_the_printer_s_video_url_at_the_proxy(self):
    # The CC1 sends the address without a scheme; clients add http://.
    payload = _video_reply(f'{PRINTER_IP}:3031/video')
    assert _rewritten_video_url(payload) == f'{ADVERTISE_IP}:8080/video'

  def test_keeps_a_scheme_when_the_printer_sends_one(self):
    payload = _video_reply(f'http://{PRINTER_IP}:3031/video')
    assert _rewritten_video_url(payload) == f'http://{ADVERTISE_IP}:8080/video'

  def test_uses_the_configured_camera_port(self):
    payload = _video_reply(f'{PRINTER_IP}:3031/video')
    result = rewrite_printer_address_str(
      payload, PRINTER_IP, ADVERTISE_IP, camera_port=18080
    )
    assert json.loads(result)['Data']['Data']['VideoUrl'] == (
      f'{ADVERTISE_IP}:18080/video'
    )

  def test_address_without_a_path_gets_the_video_path(self):
    payload = _video_reply(f'{PRINTER_IP}:3031')
    assert _rewritten_video_url(payload) == f'{ADVERTISE_IP}:8080/video'

  def test_rewrites_the_flat_reply_shape_too(self):
    payload = json.dumps({'Data': {'VideoUrl': f'{PRINTER_IP}:3031/video'}})
    result = rewrite_printer_address_str(
      payload, PRINTER_IP, ADVERTISE_IP, camera_port=CAMERA_PORT
    )
    assert json.loads(result)['Data']['VideoUrl'] == f'{ADVERTISE_IP}:8080/video'

  def test_rewrites_mainboard_ip_in_the_same_payload(self):
    payload = json.dumps(
      {'Data': {'MainboardIP': PRINTER_IP, 'VideoUrl': f'{PRINTER_IP}:3031/video'}}
    )
    result = json.loads(
      rewrite_printer_address_str(
        payload, PRINTER_IP, ADVERTISE_IP, camera_port=CAMERA_PORT
      )
    )
    assert result['Data']['MainboardIP'] == ADVERTISE_IP
    assert result['Data']['VideoUrl'] == f'{ADVERTISE_IP}:8080/video'

  @pytest.mark.parametrize(
    'video_url',
    [
      '',  # the camera is off
      '10.0.0.9:3031/video',  # some other device
      f'{PRINTER_IP}0:3031/video',  # an address that merely starts the same
      None,
      42,
    ],
  )
  def test_leaves_other_values_untouched(self, video_url):
    payload = _video_reply(video_url)
    result = rewrite_printer_address_str(
      payload, PRINTER_IP, ADVERTISE_IP, camera_port=CAMERA_PORT
    )
    assert result is payload

  def test_leaves_time_lapse_urls_untouched(self):
    # Time-lapse files are fetched from the printer, not from the camera port.
    payload = json.dumps(
      {'Data': {'TimeLapseVideoUrl': f'{PRINTER_IP}:3031/video/lapse.mp4'}}
    )
    result = rewrite_printer_address_str(
      payload, PRINTER_IP, ADVERTISE_IP, camera_port=CAMERA_PORT
    )
    assert result is payload

  def test_bytes_wrapper_takes_the_camera_port(self):
    payload = _video_reply(f'{PRINTER_IP}:3031/video').encode()
    result = rewrite_printer_address(
      payload, PRINTER_IP, ADVERTISE_IP, camera_port=CAMERA_PORT
    )
    assert json.loads(result)['Data']['Data']['VideoUrl'] == (
      f'{ADVERTISE_IP}:8080/video'
    )


def _video_request(enable, cmd: int = 386) -> str:
  '''A cmd 386 request as Home Assistant and the slicer send it.'''
  return json.dumps(
    {
      'Id': 'abc123',
      'Data': {
        'Cmd': cmd,
        'Data': {'Enable': enable},
        'RequestID': 'req-386',
        'MainboardID': '000000000000000000000000000000',
        'TimeStamp': 1700000386,
        'From': 0,
      },
      'Topic': 'sdcp/request/000000000000000000000000000000',
    }
  )


class TestKeepVideoEnabled:
  @pytest.mark.parametrize('off', [0, False])
  def test_turns_a_camera_off_request_into_camera_on(self, off):
    result = json.loads(keep_video_enabled_str(_video_request(off)))
    assert result['Data']['Data']['Enable'] == 1

  def test_keeps_the_rest_of_the_request(self):
    original = json.loads(_video_request(0))
    result = json.loads(keep_video_enabled_str(_video_request(0)))
    original['Data']['Data']['Enable'] = 1
    assert result == original

  def test_camera_on_request_is_untouched(self):
    payload = _video_request(1)
    assert keep_video_enabled_str(payload) is payload

  def test_other_commands_are_untouched(self):
    # 386 appears in the RequestID and TimeStamp, but the command is not 386.
    payload = _video_request(0, cmd=403)
    assert keep_video_enabled_str(payload) is payload

  @pytest.mark.parametrize(
    'payload',
    [
      'not json 386',
      '386',
      '[386]',
      '{"Data": 386}',
      '{"Data": {"Cmd": 386}}',
      '{"Data": {"Cmd": 386, "Data": "Enable"}}',
      '{"Data": {"Cmd": 386, "Data": {}}}',
      '{"Data": {"Cmd": "386", "Data": {"Enable": 0}}}',
    ],
  )
  def test_unexpected_shapes_are_untouched(self, payload):
    assert keep_video_enabled_str(payload) is payload
