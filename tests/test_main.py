'''Tests for how startup chooses between camera sharing and the plain relay.'''

from __future__ import annotations

import pytest

from src.main import create_camera_mux
from tests.conftest import make_config


class TestCreateCameraMux:
  def test_off_switch_means_no_mux(self, tmp_path):
    config = make_config(tmp_path, camera_sharing=False)
    assert create_camera_mux(config, 'cc2') is None

  @pytest.mark.parametrize(
    ('printer_type', 'expected_url'),
    [
      ('cc2', 'http://192.168.1.100:8080/?action=stream'),
      ('cc1', 'http://192.168.1.100:3031/video'),
    ],
  )
  def test_points_at_the_printer_type_s_own_camera(
    self, tmp_path, printer_type, expected_url
  ):
    config = make_config(tmp_path, printer_type=printer_type)
    mux = create_camera_mux(config, printer_type)
    assert mux is not None
    assert mux.upstream_url == expected_url

  def test_camera_listen_port_does_not_change_the_printer_address(self, tmp_path):
    # CAMERA_PORT is where the proxy listens, never where the printer does.
    config = make_config(tmp_path, camera_port=18080)
    mux = create_camera_mux(config, 'cc2')
    assert mux.upstream_url == 'http://192.168.1.100:8080/?action=stream'

  @pytest.mark.parametrize('idle_close', [0, 60, 2.5, None])
  def test_passes_the_idle_close_setting_on(self, tmp_path, idle_close):
    config = make_config(tmp_path, camera_idle_close=idle_close)
    mux = create_camera_mux(config, 'cc2')
    assert mux.idle_close_seconds == idle_close

  def test_cc1_camera_is_switched_on_by_the_proxy(self, tmp_path):
    # The CC1's camera is off after power-on; the CC2's is always on.
    cc1 = create_camera_mux(make_config(tmp_path, printer_type='cc1'), 'cc1')
    cc2 = create_camera_mux(make_config(tmp_path, printer_type='cc2'), 'cc2')
    assert cc1.wakes_camera is True
    assert cc2.wakes_camera is False
