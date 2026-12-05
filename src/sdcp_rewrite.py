'''Rewrites of SDCP (CC1) payloads that pass through the proxy.

The CC1 tells clients where to find it inside its own JSON payloads:
discovery replies, status frames and HTTP responses carry MainboardIP.
Clients trust those fields over the address they were configured with,
so a proxy that relays them untouched gets bypassed. These helpers
replace the printer's address with the proxy's.

Every helper returns its input unchanged (the same object) when there is
nothing to rewrite, so callers can cheaply tell whether anything changed.
'''

from __future__ import annotations

import json
from typing import Any


def rewrite_printer_address_str(
  payload: str, printer_ip: str, advertise_ip: str
) -> str:
  '''
  Replace MainboardIP values equal to printer_ip with advertise_ip.

  Returns the payload unchanged when it is not valid JSON or contains no
  matching field. Only exact MainboardIP fields are touched — strings that
  merely embed the printer address (e.g. the video stream URL) are left
  alone so direct-to-printer streams keep working.
  '''
  try:
    data = json.loads(payload)
  except (ValueError, json.JSONDecodeError):
    return payload
  if not _rewrite_in_place(data, printer_ip, advertise_ip):
    return payload
  return json.dumps(data)


def rewrite_printer_address(
  payload: bytes, printer_ip: str, advertise_ip: str
) -> bytes:
  '''Bytes wrapper around rewrite_printer_address_str.'''
  try:
    text = payload.decode('utf-8')
  except UnicodeDecodeError:
    return payload
  result = rewrite_printer_address_str(text, printer_ip, advertise_ip)
  if result is text:
    return payload
  return result.encode('utf-8')


def _rewrite_in_place(node: Any, printer_ip: str, advertise_ip: str) -> bool:
  changed = False
  if isinstance(node, dict):
    for key, value in node.items():
      if key == 'MainboardIP' and value == printer_ip:
        node[key] = advertise_ip
        changed = True
      else:
        changed = _rewrite_in_place(value, printer_ip, advertise_ip) or changed
  elif isinstance(node, list):
    for item in node:
      changed = _rewrite_in_place(item, printer_ip, advertise_ip) or changed
  return changed
