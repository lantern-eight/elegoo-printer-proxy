'''Configuration loaded from environment variables.'''

from __future__ import annotations

import ipaddress
import os
from dataclasses import dataclass, field
from zoneinfo import ZoneInfo


def _parse_timezone() -> ZoneInfo:
  name = (os.getenv('GCODE_TZ') or 'UTC').strip() or 'UTC'
  return ZoneInfo(name)


def _parse_optional_ip(env_var: str) -> str | None:
  '''Parse an IPv4 address from *env_var*, or None when unset/blank.

  IPv4 only: consumers interpolate this value into URLs, Host headers,
  and SDCP MainboardIP payloads without IPv6 bracket handling.
  '''
  raw = os.getenv(env_var)
  if not raw or not raw.strip():
    return None
  try:
    return str(ipaddress.IPv4Address(raw.strip()))
  except ipaddress.AddressValueError:
    raise ValueError(
      f'{env_var} must be an IPv4 address, got {raw.strip()!r}'
    ) from None


def _parse_printer_type() -> str:
  raw = (os.getenv('PRINTER_TYPE') or 'auto').strip().lower()
  if raw not in ('cc1', 'cc2', 'auto'):
    raise ValueError(f"PRINTER_TYPE must be 'cc1', 'cc2', or 'auto', got '{raw}'")
  return raw


def _parse_port(env_var: str, default: int) -> int:
  value = int(os.getenv(env_var, str(default)))
  if not 1 <= value <= 65535:
    raise ValueError(f'{env_var} must be in range 1-65535, got {value}')
  return value


def _parse_non_negative_int(env_var: str, default: str) -> int:
  value = int(os.getenv(env_var, default))
  if value < 0:
    raise ValueError(f'{env_var} must be non-negative, got {value}')
  return value


_TRUE_WORDS = frozenset(('true', '1', 'yes', 'on'))
_FALSE_WORDS = frozenset(('false', '0', 'no', 'off'))


def _parse_bool(env_var: str, default: bool) -> bool:
  '''Parse an on/off switch. Unset or blank means *default*.

  Anything unrecognised is an error rather than "off", so a misspelt
  value cannot silently disable (or fail to disable) a feature.
  '''
  raw = (os.getenv(env_var) or '').strip().lower()
  if not raw:
    return default
  if raw in _TRUE_WORDS:
    return True
  if raw in _FALSE_WORDS:
    return False
  raise ValueError(f'{env_var} must be true or false, got {raw!r}')


def _parse_camera_idle_close() -> float | None:
  '''Seconds to keep the printer camera connection with nobody watching.

  `never` (None) keeps it open. Unset or blank means 60.
  '''
  raw = (os.getenv('CAMERA_IDLE_CLOSE') or '').strip().lower()
  if not raw:
    return 60
  if raw == 'never':
    return None
  try:
    seconds = float(raw)
  except ValueError:
    seconds = -1.0
  if not 0 <= seconds < float('inf'):
    raise ValueError(
      f"CAMERA_IDLE_CLOSE must be a number of seconds (0 or more) or 'never', "
      f'got {raw!r}'
    )
  return int(seconds) if seconds.is_integer() else seconds


@dataclass(frozen=True)
class Config:
  printer_ip: str | None = field(
    default_factory=lambda: _parse_optional_ip('PRINTER_IP')
  )
  printer_type: str = field(default_factory=_parse_printer_type)

  http_port: int = field(
    default_factory=lambda: _parse_port('HTTP_PORT', 80),
  )
  mqtt_port: int = field(
    default_factory=lambda: _parse_port('MQTT_PORT', 1883),
  )
  camera_port: int = field(
    default_factory=lambda: _parse_port('CAMERA_PORT', 8080),
  )
  mqtt_ws_port: int = field(
    default_factory=lambda: _parse_port('MQTT_WS_PORT', 9001),
  )
  ws_port: int = field(
    default_factory=lambda: _parse_port('WS_PORT', 3030),
  )
  discovery_port: int = field(
    default_factory=lambda: _parse_port('DISCOVERY_PORT', 3000),
  )

  # LAN address the proxy is reachable on (the per-printer host IP).
  # Required for CC1 slicer redirection: discovery replies and WS frames
  # advertise this address as MainboardIP so uploads route through the
  # proxy instead of going straight to the printer.
  advertise_ip: str | None = field(
    default_factory=lambda: _parse_optional_ip('ADVERTISE_IP')
  )

  gcode_dir: str = field(default_factory=lambda: os.getenv('GCODE_DIR', '/data/gcode'))
  retention_days: int = field(
    default_factory=lambda: _parse_non_negative_int('RETENTION_DAYS', '90'),
  )
  gcode_timezone: ZoneInfo = field(default_factory=_parse_timezone)

  # Seconds before an incomplete chunked upload is discarded
  upload_timeout: int = field(
    default_factory=lambda: _parse_non_negative_int('UPLOAD_TIMEOUT', '300'),
  )

  # Maximum request body size in bytes (0 = unlimited).
  # Must exceed the largest single-shot G-code upload the slicer may send.
  # Default 256 MB is sufficient for typical G-code; raise via env for huge prints.
  max_body_size: int = field(
    default_factory=lambda: int(os.getenv('MAX_BODY_SIZE', str(256 * 1024 * 1024))),
  )

  store_gcode: bool = field(
    default_factory=lambda: _parse_bool('STORE_GCODE', default=False),
  )

  # Camera sharing: every viewer of this proxy's camera port shares one
  # connection to the printer, which only allows four. Off restores the
  # plain TCP pass-through (one printer connection per viewer).
  camera_sharing: bool = field(
    default_factory=lambda: _parse_bool('CAMERA_SHARING', default=True),
  )
  # Seconds the shared printer connection stays open after the last viewer
  # leaves; None (CAMERA_IDLE_CLOSE=never) keeps it open.
  camera_idle_close: float | None = field(default_factory=_parse_camera_idle_close)

  log_level: str = field(default_factory=lambda: os.getenv('LOG_LEVEL', 'INFO'))
