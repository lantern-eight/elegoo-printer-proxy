# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added

### Fixed

### Changed

### Removed

### Deprecated

### Security


## [2.1.0] - 2026-12-05

### Added

- **Camera sharing**, on by default for both printers. The printers allow four
  camera connections (measured on the CC1 and the CC2). The proxy now holds one
  and serves every viewer from it on the camera port (8080), so Home Assistant
  dashboards, the slicer, and a detector no longer compete for them.
  - The printer connection opens with the first viewer and closes 60 seconds
    after the last one leaves. `CAMERA_IDLE_CLOSE` sets the seconds, or `never`.
  - If the printer goes quiet for 30 seconds, drops, or refuses the connection,
    the proxy reconnects, waiting 2 seconds and then twice as long each time, up
    to 10 minutes. Viewers stay connected and the picture resumes by itself.
  - CC1: the camera address the printer hands out (`VideoUrl`) is rewritten to the
    proxy's, so the slicer and a Home Assistant entry added by the proxy's IP
    watch the shared stream. Needs `ADVERTISE_IP`.
  - CC1: a client closing its camera view no longer freezes everyone else's. The
    relay turns the "camera off" command (`Cmd 386`, `Enable: 0`) into "on" while
    the shared connection is open.
  - CC1: the camera is off after power-on, and after any client that reaches the
    printer directly switches it off, until a client switches it on. The proxy
    sends that command itself when someone is watching and no picture arrives,
    so a detector or a browser gets a picture without Home Assistant or the
    slicer having to open the camera first.
  - `CAMERA_SHARING=false` turns all of it off and restores the plain pass-through.
- `GET /api/camera/snapshot` returns the newest camera frame as a JPEG, from the
  shared connection. Meant for detectors and anything else that polls.
- `GET /api/health` reports the camera: state, viewers, frames, reconnects, and the
  age of the last frame.

### Changed

- The camera port (8080) answers with the shared stream on every path, instead of
  relaying bytes to the printer's port 8080. On a CC1 that port was closed, so it
  did nothing before.
- CC1 clients that connect through the proxy are now sent to the proxy for the
  camera (see above). The proxy has to be reachable on `CAMERA_PORT` under the
  same port number; the example compose file already publishes it.
- Large responses passed through from the printer (G-code downloads, time-lapse
  videos; anything over 1 MiB) are streamed instead of being read into memory
  first. Home Assistant can read whole G-code files through the CC1 proxy.
- `STORE_GCODE` must be `true`/`false` (also `1`/`0`, `yes`/`no`, `on`/`off`). A
  value that is none of these used to count as `false`; it now stops the proxy at
  startup with a message, like the other settings do.


## [2.0.1] - 2026-11-07

### Fixed

- `per_slot_cost` is this print's cost per slot, from `; filament cost`. The config
  block's `; filament_cost` (the price per kg set in the slicer) comes later in the
  file and replaced it, so the API reported e.g. `[20, 20, 20, 20]` instead of
  `[0.0, 0.06, 0.0, 0.0]`.
- `per_slot_density` and `per_slot_diameter` are filled in. ElegooSlicer writes
  these lists with commas (`1.25,1.26,1.26,1.26`), which the parser, expecting
  semicolons, rejected, so both were always empty.

## [1.2.0] - 2026-03-18

### Added

- per slot filament_density parsed from `; filament_density`
- per slot filament_diameter parsed from `; filament_diameter`

## [1.1.0] - 2026-03-17

### Added

Parse new fields from G-code file:
- filament_names parsed from `; filament_settings_id`
- total_filament_changes parsed from `; total filament change`
    - Fallback to inferred value from per-slot usage when slicer omits
      `; total filament change` (e.g. by-object multicolor with one color per object)
- per slot filament_cost parsed from `; filament_cost`

## [1.0.0] - 2026-03-16

### Initial Release

- HTTP reverse proxy that intercepts `PUT /upload` and captures G-code files.
- Support for chunked uploads (Content-Range) and single-shot uploads.
- MQTT and MJPEG camera TCP pass-through for slicer Device page compatibility.
- Configurable retention (auto-delete files older than N days).
- Configurable timezone for file timestamps and date directories.
- Docker support with non-root container for port 80.
- Environment-based configuration via `.env`.
- JSON-only storage mode (default): the proxy parses G-code metadata and stores only a
  lightweight JSON sidecar file. Full `.gcode` files are discarded after parsing unless
  `STORE_GCODE=true` is set. This keeps disk usage minimal on resource-constrained
  devices like Raspberry Pi.
- REST API on the same HTTP port (80) for querying captured metadata:
  - `GET /api/filament?filename=...` — look up by original filename.
  - `GET /api/filament/latest` — most recently captured metadata.
  - `GET /api/health` — connectivity check.
- `STORE_GCODE` environment variable to opt in to archiving full `.gcode` files
  alongside JSON metadata.
- MQTT-over-WebSocket TCP pass-through on port 9001 (`MQTT_WS_PORT`). The CC2
  device view's bundled JavaScript creates its own MQTT client via WebSocket on
  port 9001, separate from the C++ library's MQTT-over-TCP on port 1883. Without
  this relay, the slicer's full Device page (controls, camera, file list,
  temperatures) showed "Offline" through the proxy while the printer list worked
  fine.
- Filename falls back to the HTTP `X-File-Name` upload header when the G-code
  content alone cannot determine it.