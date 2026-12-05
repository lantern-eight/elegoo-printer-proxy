# Elegoo Printer Proxy

A lightweight local-network proxy that sits between **Elegoo Centauri Carbon**
printers and their clients: ElegooSlicer, Home Assistant, and anything else that
watches the camera. It does two jobs:

- **Shares the camera.** The printers allow four camera connections. The proxy
  opens one and serves every viewer from it.
- **Captures G-code.** It saves the per-slot filament data of every G-code file as
  the slicer uploads it.

Supports any mix of **CC1** (Centauri Carbon) and **CC2** (Centauri Carbon 2)
printers, one proxy instance per printer.

## Why?

### The camera stops at four viewers

Both printers refuse the fifth camera connection (measured, see
[Camera Sharing](#camera-sharing)). The connections go quickly: Home Assistant
opens one for every dashboard that shows the camera and one for every snapshot,
the slicer's Device page opens one, and anything that watches a print all day
(failure detection, a time-lapse recorder) holds one for good. Whoever comes fifth
gets no picture.

Through the proxy the printer sees one camera connection, however many viewers
there are.

### Per-slot filament data

Printers' Canvas (AMS) systems report only a *total* filament usage value to network
clients. The **per-slot breakdown** (how much each spool contributed) exists only inside
the G-code file.

The proxy saves a copy of every G-code file's metadata as it passes through,
enabling per-spool filament tracking with Home Assistant + Spoolman. It is one IP
change in the slicer: the proxy forwards all traffic to the printer, so the
slicer's Device page (controls, camera, file list) works normally.

> **Note:** When this proxy was written there was no known way to read a file back
> from a printer on stock firmware. There is one: the CC2 serves stored files at
> `GET /download` on port 80, and the CC1 at `GET /local/<name>` on port 3030. A
> Home Assistant setup that reads the G-code from the printer after a print does
> not need the capture half of this proxy. Capture stays for setups that use it,
> and camera sharing works with or without it.

## How It Works

```
ElegooSlicer ──upload──▶ Proxy ──forward──▶ Printer
                           │
                           ├── parse G-code head/tail (~68 KB)
                           └── save JSON metadata to gcode-archive/
                              (optionally keep full .gcode file)

Slicer ────────┐
Home Assistant ├──▶ Proxy ──one camera connection──▶ Printer
Detector ──────┘
```

Each printer type speaks a different protocol, so the proxy starts different
services depending on `PRINTER_TYPE`:

**CC2** (MQTT-based):

| Port | Protocol | Behavior |
|------|----------|----------|
| 80   | HTTP     | Intercepts `PUT /upload`, saves metadata, forwards to printer. Also serves the REST API (`/api/*`). |
| 1883 | MQTT     | Transparent TCP pass-through (used by the slicer's C++ library) |
| 9001 | MQTT-WS  | Transparent TCP pass-through (MQTT over WebSocket, used by the Device page's JS) |
| 8080 | MJPEG    | Shared camera stream: one connection to the printer, any number of viewers. See [Camera Sharing](#camera-sharing). |

The CC2 exposes MQTT on two ports: 1883 (TCP, used by the slicer's C++ elegoo-link
library) and 9001 (WebSocket, used by the Device page's bundled JavaScript). Both
must be proxied for full functionality.

**CC1** (WebSocket/SDCP-based):

| Port | Protocol | Behavior |
|------|----------|----------|
| 3030 | WS + HTTP | Relays the SDCP WebSocket (status, controls) and intercepts multipart `POST /uploadFile/upload` chunks. Rewrites `MainboardIP` and the camera address (`VideoUrl`) in relayed frames to the proxy's own. Large downloads (G-code, time-lapse) are streamed, not held in memory. |
| 3000/udp | SDCP discovery | Forwards discovery probes to the printer and rewrites `MainboardIP` in the reply, so the slicer routes uploads through the proxy. Requires `ADVERTISE_IP`. |
| 80   | HTTP     | Intercepts multipart `POST /uploadFile/upload` chunks. Also serves the REST API (`/api/*`), rewrites `MainboardIP` in passed-through responses, and forwards everything else to the printer. |
| 8080 | MJPEG    | Shared camera stream. The printer's own camera is on port 3031; the proxy fetches it from there and tells clients to come here instead. See [Camera Sharing](#camera-sharing). |

The CC1 firmware serves its upload endpoint on **both** port 3030 (SDCP) and
port 80 (its web UI port). ElegooSlicer uploads on port 80: it builds the
upload URL from the device's address with no explicit port, so HTTP's default
wins (confirmed in Elegoo's open-source `elegoo-link` adapter). The proxy
intercepts `POST /uploadFile/upload` on both listeners (each with its own
capture instance), so uploads are archived whichever port a client picks.
The slicer sends all chunks for a given upload on the same port, so the
per-listener instances do not need to share state.

**Why the `MainboardIP` rewrite matters:** the slicer takes the printer's
address from SDCP payloads (discovery replies, status frames) rather than the
configured connection address — so without the rewrite it connects its
WebSocket to the proxy but sends uploads straight to the printer, bypassing
capture. `ADVERTISE_IP` tells the proxy which address to present as the
printer's.

**The camera address is rewritten too.** The printer hands clients a stream URL
embedding its real address (`VideoUrl`, port 3031). With camera sharing on, the
proxy replaces it with its own, so the slicer and Home Assistant watch the shared
stream. See [Camera Sharing](#camera-sharing).

### CC2 Upload Protocol

The slicer uses a **chunked upload** protocol: it splits the G-code file into many
small HTTP PUT requests, each carrying a `Content-Range` header (e.g.,
`bytes 0-262143/52428800`). The proxy accumulates chunks into a temp file and
finalizes when all bytes arrive. Each individual request body is only a few hundred
KB, so even a 500 MB file never requires loading the whole thing in one request.

In rare cases (small files, non-standard clients) the slicer may send the entire file
in a single PUT request with no `Content-Range` header. The proxy streams such
single-shot uploads to disk to avoid OOM on resource-constrained hosts.

### CC1 Upload Protocol

Chunked as well, but as multipart form POSTs: each 1 MB chunk carries the upload's
UUID, byte offset, total size, and MD5. The proxy reassembles chunks by UUID,
forwards each request to the printer verbatim, and archives the file once the
printer confirms the final chunk. ElegooSlicer sends these POSTs to port 80;
the printer also accepts them on port 3030, and the proxy captures on both.

## Camera Sharing

Both printers serve the camera as MJPEG over HTTP, and both stop at four
connections. Measured on 2026-12-05 (CC2 firmware 02.01.01.13, CC1 firmware
V1.4.49):

| | CC2 | CC1 |
|---|---|---|
| Stream | `http://<printer>:8080/?action=stream` | `http://<printer>:3031/video` |
| Connections allowed | 4 | 4 |
| What the fifth gets | Connection reset | `HTTP 500` (`too many client`), then an open socket with no picture |
| Frames | About 20 a second, about 34 KB each | About 10 a second, about 42 KB each |

The proxy keeps **one** connection to the printer's camera and serves every viewer
from it:

- **Opened when needed.** The first viewer opens the printer connection. It closes
  60 seconds after the last viewer leaves (`CAMERA_IDLE_CLOSE`), so an unwatched
  printer is left alone.
- **Whole frames, newest first.** Each viewer is sent the newest complete frame. A
  slow viewer skips frames; it never slows the others down.
- **Recovers by itself.** If the printer sends nothing for 30 seconds, drops the
  connection, or refuses it (someone else holds all four), the proxy reconnects.
  It waits 2 seconds, then twice as long each time, up to 10 minutes. Viewers stay
  connected throughout and the picture resumes when the printer's does.
- **Up to 32 viewers.** The next one gets `503`.

### Where to point each client

| Client | CC2 | CC1 |
|---|---|---|
| Browser, a detector, any MJPEG client | `http://<proxy-ip>:8080/` | `http://<proxy-ip>:8080/` |
| Single frames | `http://<proxy-ip>/api/camera/snapshot` | `http://<proxy-ip>/api/camera/snapshot` |
| Home Assistant | Set **Proxy Host** to the proxy's IP | Add the printer by the proxy's IP |
| ElegooSlicer | Stays direct to the printer (one of the four) | Shared, nothing to set |

The stream is served on every path of the camera port, so the printer's own URLs
(`/?action=stream`, `/video`) work against the proxy unchanged.

For anything that only needs a picture now and then, use the snapshot endpoint
(see [REST API](#rest-api)). It is served from the same shared connection, so
polling it adds nothing on the printer.

```bash
curl -o frame.jpg http://<proxy-ip>/api/camera/snapshot   # one frame
curl http://<proxy-ip>/api/health                         # camera state and viewers
```

To watch the stream, open `http://<proxy-ip>:8080/` in a browser.

### CC2: the slicer stays direct

The CC2 gives the slicer its camera address inside the MQTT connection, which the
proxy passes through untouched. The slicer's Device page therefore still connects
to the printer itself and uses one of the four connections. Everything else can
share the proxy's one.

### CC1: what else the proxy does

The first two happen in the SDCP relay on port 3030 and need `ADVERTISE_IP`.

- **Camera address.** The printer gives clients its camera address as `VideoUrl`.
  The relay replaces it with `<ADVERTISE_IP>:<CAMERA_PORT>/video`. Clients use that
  address as given, port included, so `CAMERA_PORT` has to be published on the same
  port number (the example compose file does this).
- **Camera off.** The CC1 has one camera switch for everybody: when any client
  closes its camera view it tells the printer to stop (`Cmd 386`, `Enable: 0`),
  which freezes every other viewer. While the proxy's connection to the camera is
  open, the relay sends `Enable: 1` in its place. This only covers clients that
  connect through the proxy.
- **Camera on.** The CC1's camera can be off. After power-on its camera port
  answers but sends no picture. After any client switched it off, the port
  answers `HTTP 500` (`camera not ready`). Either way it stays off until a client
  sends `Cmd 386`, `Enable: 1`. The slicer and Home Assistant do that when someone
  opens a camera view; a detector reading the stream never does. So when someone
  is looking and the printer refuses the stream, or leaves it quiet for 2
  seconds, the proxy sends the command itself, over a short connection of its
  own to the printer's port 3030. Measured: a snapshot of a camera that was off
  came back in 1 second, and a viewer who was watching when another client
  switched the camera off lost 3 seconds of picture.

### Turning it off

`CAMERA_SHARING=false` restores the behavior before v2.1.0: the camera port is a
plain TCP pass-through to the printer's port 8080 (each viewer is a printer
connection on the CC2; closed on the CC1), `VideoUrl` is left alone, and the
snapshot endpoint answers `404`.

### Credit

The CC1's shared camera switch and its viewer limit were first written up in
[pycentauri][pycentauri]'s protocol notes, which also has its own MJPEG
broadcaster. The code here was written separately.

## One IP per printer

**Every printer's proxy gets its own dedicated LAN IP.**

1. **The slicer only accepts an IP address** — there is no port override in its
   printer settings. The proxy must be reachable on the exact ports the printer
   protocol dictates.
2. **Connections carry no printer identity.** An incoming `PUT /upload` or MQTT
   connection says nothing about *which* CC2 it is destined for, so one listener
   can't route between two same-type printers.
3. Therefore two printers of the same type would collide on ports if their proxies
   shared an IP. Giving each proxy its own IP makes port collisions **structurally
   impossible** — for any number of printers, including future models that reuse
   the same ports.

Scaling to another printer is: add one IP, copy one compose service block, create
one env file. The IPs are cheap — secondary addresses on the Docker host's existing
network interface, no extra hardware or VMs.

Pick proxy IPs **outside your router's DHCP pool** (or reserve them) so the router
never hands them to another device. The host claims them directly, the router is
not asked.

## Quick Start

```bash
# 1. Clone repo, cd to it

# 2. Compose file — set one service per printer, with your chosen proxy IPs
cp docker-compose.example.yml docker-compose.yml
# Edit: proxy IPs in the port bindings, one service block per printer

# 3. Env files — one per printer
cp .env.example .env.cc2   # set PRINTER_IP=<real CC2 IP>, PRINTER_TYPE=cc2
cp .env.example .env.cc1   # set PRINTER_IP=<real CC1 IP>, PRINTER_TYPE=cc1

# 4. Give the host the proxy IPs (persistent across reboots)
sudo ./scripts/setup_macos_ips.sh          # macOS — reads IPs from docker-compose.yml
# macOS also needs a one-time Docker Desktop setting — see
#   "macOS: enable privileged port mapping" below
# Linux equivalent: sudo ip addr add <proxy-ip>/24 dev eth0
#   (persist via your distro's network config, e.g. netplan/systemd-networkd)

# 5. Build and run
docker compose up -d --build

# 6. Verify each proxy from another machine
curl http://<proxy-ip>/api/health          # {"status": "ok", "printer_type": ...}
```

Then point the slicer at the proxy IPs (see [Slicer Setup](#slicer-setup)).

### What the macOS script does

Docker Desktop on macOS can't give containers their own LAN IPs (macvlan doesn't
escape its hidden VM), but it *can* bind published ports to a specific host IP.
So the host carries one extra IP per printer, and each container binds only its
printer's IP.

`scripts/setup_macos_ips.sh` creates those IPs as macOS **network services** — the
CLI equivalent of System Settings → Network → adding a service on the same
Ethernet port — using `networksetup`. Services persist across reboots (a plain
`ifconfig alias` would not) and show up in System Settings where they're easy to
inspect or remove. The script is idempotent: re-run it after adding a printer to
the compose file.

### macOS: Enable privileged port mapping (one-time)

macOS allows unprivileged processes to bind ports below 1024 **only on the
wildcard address** (`0.0.0.0`). Binding a *specific* IP to port 80 — exactly what
this deployment does — requires root, so Docker Desktop must delegate those binds
to its privileged helper (`com.docker.vmnetd`). Without the helper installed,
`docker compose up` fails with:

```
Error response from daemon: ports are not available: exposing port
TCP 192.168.x.x:80 -> 127.0.0.1:0: connecting to /var/run/com.docker.vmnetd.sock:
dial unix /var/run/com.docker.vmnetd.sock: connect: no such file or directory
```

Enable it once:

**Docker Desktop → Settings → Advanced → "Allow privileged port
mapping"**

Then Apply & restart (asks for an admin password to install the helper; the restart
briefly stops all containers on the host). The unprivileged ports (1883, 3030, 8080,
9001) never need this — only the `:80` bindings do.

`setup_macos_ips.sh` checks for this automatically: if the compose file binds a
privileged port and the helper is missing, the script exits with these
instructions. The script deliberately does not install the helper itself, it is
Docker-private machinery that Docker Desktop's settings flow and updater manage.

## Archive Layout

Parsed metadata is written per printer as lightweight JSON files. By default, full
`.gcode` files are **not** stored — only the JSON sidecar — keeping disk usage
minimal. Set `STORE_GCODE=true` to also keep the raw G-code files alongside.

```
gcode-archive/               ← on host
├── cc1/                     ← mounted at /data/gcode in the CC1 container
│   └── 2026-03-06/
│       └── 2026-03-06T19-16-22_benchy.json
└── cc2/                     ← mounted at /data/gcode in the CC2 container
    └── 2026-03-06/
        ├── 2026-03-06T19-16-22_CC2_benchy.json   ← always written
        └── 2026-03-06T19-16-22_CC2_benchy.gcode  ← only if STORE_GCODE=true
```

If permission errors writing to `gcode-archive` happen, create the per-printer
directories before first run so they're owned by the local user:
`mkdir -p gcode-archive/cc1 gcode-archive/cc2`. (If Docker creates them, they may
be root-owned.)

**Disk space note:** Even in JSON-only mode, the proxy needs enough free disk to
hold one temporary `.gcode` file at a time during upload (it streams chunks to a
temp file, parses the metadata, then deletes the temp file). Plan for at least as
much free space as the largest file the slicer might send.

## Upgrading from v1 (single-CC2 setup)

v1 ran one container with host-wide port bindings and a single `.env`. To upgrade:

```bash
# 1. Stop the old container
docker compose down

# 2. Split the config: the old .env becomes the CC2 env file
mv .env .env.cc2            # then add PRINTER_TYPE=cc2

# 3. Move the existing archive under the per-printer directory
mkdir -p gcode-archive/cc2
mv gcode-archive/20* gcode-archive/cc2/    # all date directories

# 4. New compose file with per-printer IPs (see Quick Start), then:
sudo ./scripts/setup_macos_ips.sh
docker compose up -d --build
```

Finally, update the slicer's CC2 entry from the old host IP to the CC2 proxy's new
dedicated IP.

## Configuration

Each container reads its settings from its env file (`.env.cc1` / `.env.cc2`):

| Variable | Default | Description |
|----------|---------|-------------|
| `PRINTER_IP` | `192.168.1.100` | The real printer's IP address |
| `PRINTER_TYPE` | `auto` | `cc1`, `cc2`, or `auto` (probes the printer via UDP discovery at startup) |
| `HTTP_PORT` | `80` | Proxy HTTP listen port (REST API, CC2 uploads) |
| `MQTT_PORT` | `1883` | Proxy MQTT listen port (CC2) |
| `MQTT_WS_PORT` | `9001` | Proxy MQTT-over-WebSocket listen port (CC2 Device page JS) |
| `WS_PORT` | `3030` | Proxy WebSocket/SDCP listen port (CC1 control + uploads) |
| `DISCOVERY_PORT` | `3000` | Proxy UDP discovery relay listen port (CC1) |
| `ADVERTISE_IP` | *(unset)* | The proxy's own LAN address (its dedicated per-printer IP). **Required for CC1 capture and CC1 camera sharing**: advertised as `MainboardIP` and in `VideoUrl` so the slicer uploads through the proxy and clients watch the shared camera. When unset, clients learn the real printer address and go around the proxy. |
| `CAMERA_PORT` | `8080` | Proxy camera listen port. On a CC1 this number is also handed to clients, so publish it on the same port. |
| `CAMERA_SHARING` | `true` | Share one printer camera connection among all viewers (see [Camera Sharing](#camera-sharing)). `false` makes the camera port a plain pass-through. |
| `CAMERA_IDLE_CLOSE` | `60` | Seconds to keep the printer's camera connection open after the last viewer leaves. `0` closes it at once, `never` keeps it open from the first viewer on. |
| `GCODE_DIR` | `/data/gcode` | Archive directory (inside container) |
| `RETENTION_DAYS` | `90` | Auto-delete files older than this (0 = keep forever) |
| `GCODE_TZ` | `UTC` | IANA timezone for file timestamps and date directories (e.g. `America/New_York`) |
| `UPLOAD_TIMEOUT` | `300` | Seconds before an incomplete chunked upload is discarded |
| `MAX_BODY_SIZE` | `268435456` (256 MB) | Maximum request body size in bytes. Caps single-shot uploads to prevent OOM on resource-constrained hosts. Chunked uploads send small requests regardless of total file size. Set to `0` to disable (not recommended). |
| `STORE_GCODE` | `false` | Keep full `.gcode` files alongside JSON metadata. When `false` (default), only lightweight JSON metadata is stored and the raw G-code is discarded after parsing. |

True/false settings accept `true`, `false`, `1`, `0`, `yes`, `no`, `on`, `off`.
Anything else stops the proxy at startup with a message naming the setting.
| `LOG_LEVEL` | `INFO` | `DEBUG`, `INFO`, `WARNING`, `ERROR` |

### Non-Root Container & Port 80

The container runs as a non-root user (`appuser`) for security. Binding to port 80
normally requires root on Linux, but the slicer expects port 80 and the printer
configuration cannot be changed. The solution is `CAP_NET_BIND_SERVICE`: the
`docker-compose.yml` adds this capability so the process can bind to privileged
ports without running as root. This is a minimal, well-understood privilege — common
for web servers and proxies — and avoids the risks of a full root container.

### Security

The proxy runs on the local network with no internet connections. There is no
authentication on the proxy, this is acceptable for LAN-only use where the proxy is not
exposed to the internet. The same goes for the camera: the shared stream and the
snapshot endpoint are as open as the printer's own camera port, to anyone who can
reach the proxy.

## Slicer Setup

- **CC2**: In the printer settings, change the printer IP from the CC2's real
  address to the CC2 proxy's IP. Controls, camera, and file list work normally.
  The camera view connects to the printer itself (see
  [Camera Sharing](#cc2-the-slicer-stays-direct)).
- **CC1**: Add the printer **manually by IP**. The slicer connects over SDCP (port
  3030) through the proxy, and controls, file list, camera, and uploads all go
  through it. The camera needs `ADVERTISE_IP` and camera sharing on (the default).

  **Do not use auto-discovery for a proxied CC1.** Discovery broadcasts reach
  the printer directly (the proxy never sees them), so the slicer records the
  printer's real address — and editing the IP on an auto-discovered entry does
  not stick: the entry is keyed by mainboard ID, and the slicer's periodic
  broadcast re-scan restores the real address within seconds. Uploads then
  bypass the proxy and are not captured. A manually added entry keeps the proxy
  IP permanently. If you already added the printer via auto-discovery, delete
  the entry and re-add it manually by IP.

## REST API

Each proxy instance exposes a lightweight REST API on its own IP (HTTP port 80)
for captured G-code metadata, camera snapshots, and health. The endpoints are the
same for both printer types. This is how the
[Elegoo Home Assistant integration][elegoo_homeassistant] retrieves per-slot
filament data from the proxy.

### Endpoints

**`GET /api/filament?filename=CC2_benchy.gcode`**

Returns the most recent JSON metadata for the given original filename. The filename
should match what the slicer embedded in the G-code (e.g. `CC2_benchy.gcode`), or
the `X-File-Name` HTTP header from the upload if the G-code content did not contain
a filename.

```json
{
  "filename": "CC2_benchy.gcode",
  "slicer_version": "ElegooSlicer 1.3.2.9",
  "generated_at": "2026-01-01 at 12:00:00 UTC",
  "captured_at": "2026-01-01T12:00:00+00:00",
  "filament": {
    "per_slot_mm": [0.0, 0.0, 0.0, 500.5],
    "per_slot_cm3": [0.0, 0.0, 0.0, 1.1],
    "per_slot_grams": [0.0, 0.0, 0.0, 1.1],
    "per_slot_cost": [0.0, 0.0, 0.0, 0.05],
    "per_slot_density": [0.0, 0.0, 0.0, 1.24],
    "per_slot_diameter": [0.0, 0.0, 0.0, 1.75],
    "filament_names": ["", "", "", "ElegooPLA-Basic-White"],
    "total_grams": 1.50,
    "total_cost": 0.05,
    "total_filament_changes": 0,
    "total_layers": 300,
    "estimated_time": "1h 18m 10s"
  }
}
```

Returns `404` if no matching file has been captured, `400` if the `filename` query
parameter is missing.

**`GET /api/filament/latest`**

Returns the most recently captured metadata, regardless of filename. Returns `404` if
no files have been captured yet.

**`GET /api/camera/snapshot`**

Returns the newest camera frame as `image/jpeg`. It comes from the shared camera
connection, so polling it costs the printer nothing extra. A snapshot counts as a
viewer: it opens the printer connection if nobody is watching and keeps it open
for `CAMERA_IDLE_CLOSE` seconds afterwards, so a poller faster than that never
causes a reconnect.

If no frame is at hand the request waits up to 5 seconds for one. `?wait=<seconds>`
changes that (above 0, at most 30).

| Status | Meaning |
|--------|---------|
| `200` | A JPEG, with `Cache-Control: no-store` |
| `400` | `wait` is not a number in range |
| `404` | Camera sharing is off (`camera_sharing_off`) |
| `503` | No frame arrived in time (`no_camera_frame`), the viewer limit is reached (`too_many_viewers`), or the proxy is shutting down (`camera_sharing_stopped`) |

**`GET /api/health`**

Returns `{"status": "ok"}` with optional `printer_ip` and `printer_type` fields
when configured, and the camera's state. Useful for checking proxy connectivity,
confirming which printer a proxy instance serves, and seeing camera sharing work.

```json
{
  "status": "ok",
  "printer_ip": "192.168.1.100",
  "printer_type": "cc2",
  "camera": {
    "sharing": true,
    "state": "streaming",
    "viewers": 3,
    "frames": 51234,
    "reconnects": 0,
    "last_frame_age_seconds": 0.04
  }
}
```

`state` is `idle` (nobody watching, no printer connection), `connecting`,
`streaming`, or `waiting_to_retry` (the printer refused or went quiet).
`viewers` counts the proxy's viewers; the printer sees one connection for all of
them. With sharing off, `camera` is `{"sharing": false}`.

## Elegoo Home Assistant Integration

Home Assistant can talk to each printer directly or through its proxy. Only the
second shares the camera.

**Through the proxy (shares the camera):**

- **CC2**: set the integration's **Proxy Host** option to the CC2 proxy's IP. MQTT,
  uploads, and the camera then go through the proxy on the printer's usual ports.
- **CC1**: add the printer **by the CC1 proxy's IP** instead of the printer's. The
  proxy's rewrites send the camera to the shared stream, and file downloads from
  the printer pass through port 3030.

Home Assistant then depends on the proxy: while the proxy is down, that printer is
unavailable in Home Assistant.

**Directly:** Home Assistant connects to the printer (MQTT for CC2, WebSocket for
CC1) and its camera views each use one of the printer's four connections. The
per-slot filament lookup below works either way.

**Per-slot filament data from the proxy:**

1. A print starts — HA learns the filename from the printer.
2. HA calls `GET /api/filament?filename=<name>` on that printer's proxy IP
   (the integration's `gcode_proxy_url` setting, one per printer).
3. The proxy returns per-slot filament weight, type, and cost data.

**Alternative: shared filesystem.** If the proxy and HA run on the same host (or share
a network mount), the HA integration can also read JSON metadata files directly from
the `gcode-archive/` directory. The REST API is the recommended default as it works
across hosts with no filesystem setup.

## Running Without Docker

Requires [uv][uv]. The proxy must use the standard printer ports for slicer
compatibility (same as with Docker). Binding to port 80 typically requires root on
Unix:

```bash
export PRINTER_IP=192.168.1.100
export PRINTER_TYPE=cc2
export GCODE_DIR=./gcode-archive

sudo uv run python -m src.main
```

Docker is recommended. It avoids privilege requirements, handles port binding
cleanly, and makes running one instance per printer straightforward.

## Development

Requires [uv][uv].

```bash
uv sync --group dev
```

### Linting & Formatting

This project uses [Ruff](https://docs.astral.sh/ruff/) for linting and formatting.

```bash
uv run ruff check .          # lint
uv run ruff check . --fix    # lint + auto-fix
uv run ruff format .         # format
```

### Pre-commit Hooks

Install the hooks once so Ruff runs automatically on every commit:

```bash
uv run pre-commit install
```

### Tests

```bash
uv run pytest
```

### CI

GitHub Actions runs linting and tests on every push to `main` and on all pull
requests.

## Protocol Notes

For the full CC2 protocol reference — MQTT topics, registration flow, file detail
responses, and stock firmware capabilities see the open-source Elegoo repos:
[CentauriCarbon2][centauricarbon2], [ElegooSlicer][elegooslicer],
[elegoo-link][elegoo_link]. Also the [CC2_PROTOCOL.md][cc2_protocol] in the
[elegoo-homeassistant][elegoo_homeassistant] repo is a good reference.

The CC1 speaks SDCP (WebSocket JSON-RPC on port 3030, UDP discovery on port 3000), at
[CentauriCarbon][centauricarbon], and the [elegoo-homeassistant][elegoo_homeassistant]
repo documents it as well.

## Releasing

Releases use git tags following [Semantic Versioning][semver] (`vMAJOR.MINOR.PATCH`).

Create the release manually at **Releases → Draft a new release** on GitHub, selecting
a tag. Use "Generate release notes" to auto-populate the changelog from merged PRs.

Or manually:

1. **Update the version** in `pyproject.toml`, then commit:

    ```toml
    version = "2.0.0"
    ```

1. **Create an annotated tag**:

    ```bash
    git tag -a v2.0.0 -m "v2.0.0"
    ```

1. **Push the commit and tag**:

    ```bash
    git push origin main --tags
    ```

1. **Create a GitHub Release** from the tag (requires [GitHub CLI](https://cli.github.com/)):

    ```bash
    gh release create v2.0.0 --generate-notes
    ```


## License

See [LICENSE](LICENSE).


[pycentauri]: https://github.com/bjan/pycentauri
[uv]: https://docs.astral.sh/uv/
[cc2_protocol]: https://github.com/danielcherubini/elegoo-homeassistant/blob/main/docs/CC2_PROTOCOL.md
[centauricarbon]: https://github.com/elegooofficial/CentauriCarbon
[centauricarbon2]: https://github.com/elegooofficial/CentauriCarbon2
[elegooslicer]: https://github.com/ELEGOO-3D/ElegooSlicer
[elegoo_link]: https://github.com/ELEGOO-3D/elegoo-link
[elegoo_homeassistant]: https://github.com/danielcherubini/elegoo-homeassistant
[semver]: https://semver.org/
