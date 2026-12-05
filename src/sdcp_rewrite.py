'''Rewrites of SDCP (CC1) payloads that pass through the proxy.

The CC1 tells clients where to find it inside its own JSON payloads:
discovery replies, status frames and HTTP responses carry MainboardIP.
Clients trust those fields over the address they were configured with,
so a proxy that relays them untouched gets bypassed. These helpers
replace the printer's address with the proxy's.

With camera sharing on, two more rewrites keep the camera on the shared
stream: the stream address the printer hands out (VideoUrl) is pointed
at the proxy's camera port, and a client's "camera off" command is
turned into "camera on" so one viewer leaving cannot freeze the picture
for everyone else.

Every helper returns its input unchanged (the same object) when there is
nothing to rewrite, so callers can cheaply tell whether anything changed.
'''

from __future__ import annotations

import json
import re
from collections.abc import Callable
from typing import Any

# SDCP command that switches the CC1's camera stream on or off and
# returns its address.
CMD_VIDEO_STREAM = 386

# The path the CC1 serves its stream on, used when a VideoUrl has none.
_CC1_VIDEO_PATH = '/video'

# A VideoUrl as the CC1 sends it ("192.168.1.100:3031/video"), with the
# scheme some firmware or relays may add.
_VIDEO_URL = re.compile(
  r'^(?P<scheme>https?://)?(?P<host>[^/:]+)(?::\d+)?(?P<path>/.*)?$'
)

_UNCHANGED = object()


def rewrite_printer_address_str(
  payload: str,
  printer_ip: str,
  advertise_ip: str,
  *,
  camera_port: int | None = None,
) -> str:
  '''
  Point the printer's own-address fields in a JSON payload at the proxy.

  MainboardIP values equal to printer_ip become advertise_ip. When
  camera_port is given (camera sharing is on), a VideoUrl on printer_ip
  becomes advertise_ip:camera_port, so clients fetch the camera from the
  proxy's shared stream. Clients use that address exactly as given, port
  included, which is why the proxy can serve it on its own camera port
  instead of the printer's 3031.

  Only those exact fields are touched: other strings that embed the
  printer address (time-lapse file URLs, for one) still point at the
  printer. Without camera_port the VideoUrl is left alone too, because
  the proxy then does not serve video.

  Returns the payload unchanged when it is not valid JSON or contains no
  matching field.
  '''
  try:
    data = json.loads(payload)
  except (ValueError, json.JSONDecodeError):
    return payload

  def replacement_for(key: str, value: Any) -> Any:
    if key == 'MainboardIP' and value == printer_ip:
      return advertise_ip
    if key == 'VideoUrl' and camera_port is not None:
      return _proxied_video_url(value, printer_ip, advertise_ip, camera_port)
    return _UNCHANGED

  if not _replace_fields(data, replacement_for):
    return payload
  return json.dumps(data)


def rewrite_printer_address(
  payload: bytes,
  printer_ip: str,
  advertise_ip: str,
  *,
  camera_port: int | None = None,
) -> bytes:
  '''Bytes wrapper around rewrite_printer_address_str.'''
  try:
    text = payload.decode('utf-8')
  except UnicodeDecodeError:
    return payload
  result = rewrite_printer_address_str(
    text, printer_ip, advertise_ip, camera_port=camera_port
  )
  if result is text:
    return payload
  return result.encode('utf-8')


def keep_video_enabled_str(payload: str) -> str:
  '''
  Turn a client's "camera off" request (cmd 386, Enable 0) into "camera on".

  On the CC1 the camera switch is global: when one client turns the
  stream off, the picture freezes for every viewer until someone turns
  it back on. Clients send "off" when their own last viewer leaves,
  unaware of anyone else. While the proxy is sharing the stream that
  would freeze viewers the client cannot see, so the request is changed
  rather than dropped: the client still gets its normal reply.

  Returns the payload unchanged for anything else.
  '''
  if str(CMD_VIDEO_STREAM) not in payload:
    return payload  # cheap exit: most frames are not camera commands
  try:
    message = json.loads(payload)
  except (ValueError, json.JSONDecodeError):
    return payload
  request = message.get('Data') if isinstance(message, dict) else None
  if not isinstance(request, dict) or request.get('Cmd') != CMD_VIDEO_STREAM:
    return payload
  arguments = request.get('Data')
  if not isinstance(arguments, dict) or 'Enable' not in arguments:
    return payload
  if arguments['Enable'] != 0:  # also matches False
    return payload
  arguments['Enable'] = 1
  return json.dumps(message)


def _proxied_video_url(
  value: Any, printer_ip: str, advertise_ip: str, camera_port: int
) -> Any:
  '''The proxy's address for a VideoUrl on printer_ip, else _UNCHANGED.'''
  if not isinstance(value, str):
    return _UNCHANGED
  match = _VIDEO_URL.match(value)
  if match is None or match['host'] != printer_ip:
    return _UNCHANGED
  scheme = match['scheme'] or ''
  path = match['path'] or _CC1_VIDEO_PATH
  return f'{scheme}{advertise_ip}:{camera_port}{path}'


def _replace_fields(node: Any, replacement_for: Callable[[str, Any], Any]) -> bool:
  '''Walk a decoded JSON value, replacing fields in place.

  replacement_for(key, value) returns the new value, or _UNCHANGED to
  keep the field and descend into it. Returns True if anything changed.
  '''
  changed = False
  if isinstance(node, dict):
    for key, value in node.items():
      replacement = replacement_for(key, value)
      if replacement is _UNCHANGED:
        changed = _replace_fields(value, replacement_for) or changed
      else:
        node[key] = replacement
        changed = True
  elif isinstance(node, list):
    for item in node:
      changed = _replace_fields(item, replacement_for) or changed
  return changed
