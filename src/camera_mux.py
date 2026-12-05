'''Camera sharing: one printer camera connection, any number of viewers.

Both printers refuse a fifth camera viewer (four slots each), and every
Home Assistant dashboard, snapshot, slicer window and detector takes a slot
of its own. CameraMux holds a single MJPEG connection to the printer and
hands each viewer a copy of the newest frame, so the printer only ever
counts one viewer however many are watching.

How it behaves:

  • The printer connection opens when the first viewer arrives and closes
    a quiet period after the last one leaves (`idle_close_seconds`; None
    keeps it open).
  • Viewers always receive whole JPEG frames. A viewer that reads slowly
    skips to the newest frame instead of falling behind or slowing others.
  • When the printer goes quiet, refuses or drops the connection, viewers
    stay attached while the mux retries, waiting longer after each failure.

Written for this project from the behavior described in the README.
pycentauri's notes on the CC1 camera (github.com/bjan/pycentauri,
docs/PROTOCOL.md) informed the design; no code is shared.
'''

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import AsyncIterable, AsyncIterator, Awaitable, Callable
from dataclasses import dataclass

import aiohttp

logger = logging.getLogger(__name__)

# Where each printer type serves its MJPEG stream: (port, path).
_PRINTER_CAMERA = {
  'cc1': (3031, '/video'),
  'cc2': (8080, '/?action=stream'),
}

# Real frames are 30-50 KB (CC1 and CC2, measured); anything near this
# size means the stream framing was lost.
DEFAULT_MAX_FRAME_BYTES = 2 * 1024 * 1024

_MAX_LINE_BYTES = 8 * 1024
_JPEG_START = b'\xff\xd8'

STATE_IDLE = 'idle'
STATE_CONNECTING = 'connecting'
STATE_STREAMING = 'streaming'
STATE_WAITING_TO_RETRY = 'waiting_to_retry'


def printer_camera_url(printer_type: str, printer_ip: str) -> str:
  '''The address of the printer's own MJPEG stream.'''
  try:
    port, path = _PRINTER_CAMERA[printer_type]
  except KeyError:
    raise ValueError(
      f'no camera address is known for printer type {printer_type!r}'
    ) from None
  return f'http://{printer_ip}:{port}{path}'


class CameraStreamError(Exception):
  '''The printer's camera stream could not be read as MJPEG.'''


class CameraRefusedError(CameraStreamError):
  '''The printer answered the stream request with an HTTP error.'''


class TooManyViewersError(Exception):
  '''The mux already serves as many viewers as it allows.'''


class CameraMuxStoppedError(Exception):
  '''The mux is not running, so it has no frames to give.'''


@dataclass(frozen=True, slots=True)
class Frame:
  sequence: int  # counts up by one per frame for the life of the mux
  jpeg: bytes
  received_at: float  # time.monotonic() when the frame was complete


# ------------------------------------------------------------------
# Frame parser
# ------------------------------------------------------------------


class _ChunkBuffer:
  '''Line and block reads over a stream that arrives in arbitrary chunks.'''

  def __init__(self, chunks: AsyncIterable[bytes]) -> None:
    self._chunks = aiter(chunks)
    self._buffer = bytearray()
    self._ended = False

  async def _fill(self) -> bool:
    '''Append the next chunk. False once the stream has ended.'''
    if self._ended:
      return False
    try:
      self._buffer += await anext(self._chunks)
    except StopAsyncIteration:
      self._ended = True
      return False
    return True

  async def read_line(self) -> bytes | None:
    '''Next line without its line ending, or None at the end of the stream.'''
    while True:
      end = self._buffer.find(b'\n')
      if end >= 0:
        line = bytes(self._buffer[:end]).rstrip(b'\r')
        del self._buffer[: end + 1]
        return line
      if len(self._buffer) > _MAX_LINE_BYTES:
        raise CameraStreamError(
          f'header line is longer than {_MAX_LINE_BYTES} bytes; not a camera stream'
        )
      if not await self._fill():
        return None

  async def read_exactly(self, count: int) -> bytes | None:
    '''Exactly *count* bytes, or None if the stream ends first.'''
    while len(self._buffer) < count:
      if not await self._fill():
        return None
    block = bytes(self._buffer[:count])
    del self._buffer[:count]
    return block

  async def read_until(self, marker: bytes, limit: int) -> bytes | None:
    '''Bytes up to *marker*, which stays unread. None if the stream ends first.'''
    searched = 0
    while True:
      end = self._buffer.find(marker, searched)
      if end >= 0:
        block = bytes(self._buffer[:end])
        del self._buffer[:end]
        return block
      if len(self._buffer) > limit:
        raise CameraStreamError(f'frame is larger than {limit} bytes')
      # The marker may straddle two chunks: re-search its last few bytes.
      searched = max(0, len(self._buffer) - len(marker) + 1)
      if not await self._fill():
        return None


async def read_frames(
  chunks: AsyncIterable[bytes],
  *,
  max_frame_bytes: int = DEFAULT_MAX_FRAME_BYTES,
) -> AsyncIterator[bytes]:
  '''Yield each JPEG from a multipart MJPEG stream.

  Deliberately tolerant about the multipart delimiter: it is learned from
  the first line of the body rather than from the Content-Type header,
  because the CC1 declares `boundary=--foo` and then sends `--foo`, which
  a strict parser rejects. Parts with a Content-Length (both printers send
  one) are read by length; parts without are read up to the next delimiter.

  Ends when the stream ends or sends its closing delimiter. Raises
  CameraStreamError when the bytes are not an MJPEG stream.
  '''
  buffer = _ChunkBuffer(chunks)
  delimiter: bytes | None = None

  while True:
    line = await buffer.read_line()
    if line is None:
      return
    if not line:
      continue  # blank line between parts
    if delimiter is None:
      if not line.startswith(b'--'):
        raise CameraStreamError(
          f'stream does not start with a multipart delimiter: {line[:40]!r}'
        )
      delimiter = line
    elif line == delimiter + b'--':
      return  # closing delimiter
    elif line != delimiter:
      raise CameraStreamError(f'expected the part delimiter, got {line[:40]!r}')

    content_length = await _read_part_headers(buffer)
    if content_length is None:
      jpeg = await buffer.read_until(b'\r\n' + delimiter, max_frame_bytes)
    elif content_length > max_frame_bytes:
      raise CameraStreamError(
        f'frame of {content_length} bytes is larger than {max_frame_bytes}'
      )
    else:
      jpeg = await buffer.read_exactly(content_length)
    if jpeg is None:
      return  # the stream ended inside a frame; drop the partial frame
    if not jpeg.startswith(_JPEG_START):
      raise CameraStreamError(f'part is not a JPEG image: starts {jpeg[:8]!r}')
    yield jpeg


async def _read_part_headers(buffer: _ChunkBuffer) -> int | None:
  '''Consume one part's header lines. Returns its Content-Length, if given.'''
  content_length = None
  while True:
    line = await buffer.read_line()
    if not line:  # blank line ends the headers; None is the end of the stream
      return content_length
    name, _, value = line.partition(b':')
    if name.strip().lower() == b'content-length':
      try:
        content_length = int(value)
      except ValueError:
        raise CameraStreamError(f'unreadable Content-Length: {value[:20]!r}') from None
      if content_length < 0:
        raise CameraStreamError(f'unreadable Content-Length: {value[:20]!r}')


# ------------------------------------------------------------------
# Retry timing
# ------------------------------------------------------------------


async def _refusal_words(response: aiohttp.ClientResponse) -> str:
  '''What the printer said when it refused, for the log: ' (camera not ready)'.

  The CC1 says why in the body: `camera not ready` when the camera is
  switched off, `too many client` when four viewers are connected.
  '''
  try:
    async with asyncio.timeout(1):
      body = await response.content.read(200)
  except (TimeoutError, aiohttp.ClientError, OSError):
    return ''
  words = ''.join(
    character for character in body.decode('latin-1') if character.isprintable()
  ).strip()
  return f' ({words[:80]})' if words else ''


class RetryBackoff:
  '''How long to wait before reconnecting: doubles after every failure.

  A printer that is powered off or has its camera switched off should not
  be hammered, so the wait grows from `initial_seconds` to
  `maximum_seconds`. The first frame after a reconnect resets it.
  '''

  def __init__(
    self, initial_seconds: float = 2.0, maximum_seconds: float = 600.0
  ) -> None:
    self._initial = initial_seconds
    self._maximum = maximum_seconds
    self._next = initial_seconds

  def next_delay(self) -> float:
    delay = self._next
    self._next = min(self._next * 2, self._maximum)
    return delay

  def reset(self) -> None:
    self._next = self._initial


# ------------------------------------------------------------------
# The mux
# ------------------------------------------------------------------


class Viewer:
  '''One viewer's place in the stream. Get one from CameraMux.viewer().'''

  def __init__(self, mux: CameraMux, last_sequence: int) -> None:
    self._mux = mux
    self._last_sequence = last_sequence

  async def next_frame(self) -> Frame:
    '''Wait for a frame this viewer has not seen and return the newest one.

    Frames that arrived while the viewer was busy are skipped, never queued.
    Raises CameraMuxStoppedError when the mux shuts down.
    '''
    frame = await self._mux._wait_for_frame_after(self._last_sequence)
    self._last_sequence = frame.sequence
    return frame


class CameraMux:
  def __init__(
    self,
    upstream_url: str,
    *,
    idle_close_seconds: float | None = 60.0,
    silence_seconds: float = 30.0,
    retry_initial_seconds: float = 2.0,
    retry_max_seconds: float = 600.0,
    viewer_retry_spacing_seconds: float = 30.0,
    connect_timeout_seconds: float = 5.0,
    fresh_frame_seconds: float = 2.0,
    max_frame_bytes: int = DEFAULT_MAX_FRAME_BYTES,
    max_viewers: int = 32,
    wake_camera: Callable[[], Awaitable[object]] | None = None,
    wake_after_seconds: float = 2.0,
  ) -> None:
    '''
    upstream_url: the printer's MJPEG stream (see printer_camera_url).
    idle_close_seconds: how long to keep the printer connection after the
      last viewer leaves; None never closes it.
    silence_seconds: with viewers attached, reconnect after this long
      without a complete frame.
    retry_initial_seconds, retry_max_seconds: the wait before a reconnect,
      doubling from the first to the second (see RetryBackoff).
    viewer_retry_spacing_seconds: a viewer that arrives during a long retry
      wait triggers an immediate attempt, at most once per this interval,
      so a person opening the camera is not left waiting out a ten-minute
      backoff, and a polling client still cannot hammer the printer.
    connect_timeout_seconds: how long to wait for the printer to accept the
      connection and answer the request.
    fresh_frame_seconds: a new viewer is shown the last frame straight away
      if it is newer than this; otherwise it waits for the next one.
    max_frame_bytes: larger frames are treated as a broken stream.
    max_viewers: viewers beyond this are refused, to protect the host.
    wake_camera: switches the printer's camera on (see cc1_camera) and
      returns whether the printer acknowledged. Called when someone is
      looking and the printer either refuses the stream or leaves the
      connection open and quiet for `wake_after_seconds`. At most once per
      connection, so repeats follow the reconnect schedule. None for a
      printer whose camera is always on.
    wake_after_seconds: shorter than a snapshot's default wait, so the
      first snapshot of a camera that is off still gets its picture.
    '''
    self._upstream_url = upstream_url
    self._idle_close_seconds = idle_close_seconds
    self._silence_seconds = silence_seconds
    self._viewer_retry_spacing_seconds = viewer_retry_spacing_seconds
    self._connect_timeout_seconds = connect_timeout_seconds
    self._fresh_frame_seconds = fresh_frame_seconds
    self._max_frame_bytes = max_frame_bytes
    self._max_viewers = max_viewers
    self._wake_camera = wake_camera
    self._wake_after_seconds = wake_after_seconds
    self._backoff = RetryBackoff(retry_initial_seconds, retry_max_seconds)

    self._session: aiohttp.ClientSession | None = None
    self._reader_task: asyncio.Task | None = None
    self._idle_timer: asyncio.TimerHandle | None = None
    self._frame_ready = asyncio.Condition()
    self._retry_now = asyncio.Event()
    self._last_attempt_at = 0.0
    # When the printer connection last showed life: it opened, or sent a frame.
    self._last_activity_at = 0.0
    # When a viewer last joined or left.
    self._last_viewer_at = 0.0
    # True from a refused stream request until the next frame.
    self._refused_since_last_frame = False

    self._state = STATE_IDLE
    self._latest: Frame | None = None
    self._viewer_count = 0
    self._frame_count = 0
    self._reconnect_count = 0

  # ---- start and stop ----

  async def start(self) -> None:
    timeout = aiohttp.ClientTimeout(
      total=None, sock_connect=self._connect_timeout_seconds
    )
    # Never reuse a connection: a full CC1 answers HTTP 500 and then leaves
    # the socket open, so a pooled connection would swallow the next attempt.
    connector = aiohttp.TCPConnector(force_close=True)
    self._session = aiohttp.ClientSession(timeout=timeout, connector=connector)

  async def stop(self) -> None:
    '''Close the printer connection and release every waiting viewer.'''
    session, self._session = self._session, None
    self._cancel_idle_timer()
    await self._stop_reader()
    if session is not None:
      await session.close()
    async with self._frame_ready:
      self._frame_ready.notify_all()

  # ---- viewers ----

  @contextlib.asynccontextmanager
  async def viewer(self) -> AsyncIterator[Viewer]:
    '''Attach a viewer for the duration of the `async with` block.

    Opens the printer connection if this is the first viewer. Raises
    TooManyViewersError at the viewer limit and CameraMuxStoppedError when
    the mux is not running.
    '''
    if self._session is None:
      raise CameraMuxStoppedError('camera sharing is not running')
    if self._viewer_count >= self._max_viewers:
      raise TooManyViewersError(f'already serving {self._max_viewers} viewers')

    self._viewer_count += 1
    self._last_viewer_at = time.monotonic()
    self._cancel_idle_timer()
    self._ensure_reader()
    self._hurry_retry()
    try:
      yield Viewer(self, self._starting_sequence())
    finally:
      self._viewer_count -= 1
      self._last_viewer_at = time.monotonic()
      if self._viewer_count == 0:
        self._start_idle_timer()

  async def latest_frame(self, wait_seconds: float = 5.0) -> Frame | None:
    '''One current frame for a snapshot, or None if none arrives in time.

    Counts as a viewer while it waits, so repeated snapshots keep sharing
    the one printer connection instead of opening their own.
    '''
    async with self.viewer() as viewer:
      try:
        async with asyncio.timeout(wait_seconds):
          return await viewer.next_frame()
      except TimeoutError:
        return None

  def _starting_sequence(self) -> int:
    '''The sequence a new viewer has "already seen".

    One below the latest frame when that frame is fresh, so the viewer gets
    a picture at once; otherwise the latest, so it waits for a new one
    rather than being shown a stale image.
    '''
    latest = self._latest
    if latest is None:
      return 0
    age = time.monotonic() - latest.received_at
    if age <= self._fresh_frame_seconds:
      return latest.sequence - 1
    return latest.sequence

  async def _wait_for_frame_after(self, sequence: int) -> Frame:
    async with self._frame_ready:
      await self._frame_ready.wait_for(
        lambda: (
          self._session is None
          or (self._latest is not None and self._latest.sequence > sequence)
        )
      )
      if self._session is None:
        raise CameraMuxStoppedError('camera sharing stopped')
      assert self._latest is not None
      return self._latest

  # ---- status ----

  @property
  def upstream_url(self) -> str:
    '''The printer stream this mux reads.'''
    return self._upstream_url

  @property
  def idle_close_seconds(self) -> float | None:
    '''Seconds the printer connection outlives the last viewer; None is never.'''
    return self._idle_close_seconds

  @property
  def upstream_open(self) -> bool:
    '''True while the mux holds, or is trying to regain, the printer connection.

    This includes the quiet period after the last viewer leaves.
    '''
    return self._reader_task is not None and not self._reader_task.done()

  @property
  def wakes_camera(self) -> bool:
    '''True if this mux switches the printer's camera on when it is off.'''
    return self._wake_camera is not None

  def stats(self) -> dict:
    '''A snapshot of the mux for /api/health.'''
    age = None
    if self._latest is not None:
      age = round(time.monotonic() - self._latest.received_at, 1)
    return {
      'state': self._state,
      'viewers': self._viewer_count,
      'frames': self._frame_count,
      'reconnects': self._reconnect_count,
      'last_frame_age_seconds': age,
    }

  # ---- idle close ----

  def _start_idle_timer(self) -> None:
    if self._idle_close_seconds is None or not self.upstream_open:
      return
    loop = asyncio.get_running_loop()
    self._idle_timer = loop.call_later(
      self._idle_close_seconds, self._close_upstream_if_idle
    )

  def _cancel_idle_timer(self) -> None:
    if self._idle_timer is not None:
      self._idle_timer.cancel()
      self._idle_timer = None

  def _close_upstream_if_idle(self) -> None:
    self._idle_timer = None
    if self._viewer_count == 0 and self.upstream_open:
      logger.info(
        'Camera: nobody has watched for %gs, closing the printer connection',
        self._idle_close_seconds,
      )
      assert self._reader_task is not None
      self._reader_task.cancel()

  # ---- printer connection ----

  def _ensure_reader(self) -> None:
    if not self.upstream_open:
      self._reader_task = asyncio.create_task(
        self._run_reader(), name='camera-mux-reader'
      )

  async def _stop_reader(self) -> None:
    task, self._reader_task = self._reader_task, None
    if task is not None and not task.done():
      task.cancel()
      await asyncio.gather(task, return_exceptions=True)

  def _hurry_retry(self) -> None:
    '''Let an arriving viewer end a retry wait early (rate limited).'''
    if self._state != STATE_WAITING_TO_RETRY:
      return
    waited = time.monotonic() - self._last_attempt_at
    if waited >= self._viewer_retry_spacing_seconds:
      self._retry_now.set()

  async def _run_reader(self) -> None:
    '''Hold the printer connection, reconnecting for as long as anyone watches.'''
    try:
      while True:
        self._state = STATE_CONNECTING
        self._last_attempt_at = time.monotonic()
        try:
          await self._read_stream()
          reason = 'the printer closed the stream'
        except TimeoutError:
          reason = 'the printer did not answer in time'
        except CameraRefusedError as error:
          reason = str(error)
          if await self._wake_after_refusal(reason):
            continue
        except (aiohttp.ClientError, OSError, CameraStreamError) as error:
          reason = str(error) or type(error).__name__

        if self._viewer_count == 0:
          logger.info('Camera: printer connection ended (%s); nobody watching', reason)
          return
        delay = self._backoff.next_delay()
        self._reconnect_count += 1
        logger.warning(
          'Camera: printer connection ended (%s); retrying in %gs', reason, delay
        )
        self._state = STATE_WAITING_TO_RETRY
        self._retry_now.clear()
        with contextlib.suppress(TimeoutError):
          async with asyncio.timeout(delay):
            await self._retry_now.wait()
    finally:
      self._state = STATE_IDLE

  async def _read_stream(self) -> None:
    '''One printer connection: publish its frames until it ends or goes quiet.

    Raises CameraStreamError after `silence_seconds` without a complete
    frame, and TimeoutError if the printer does not answer the request.
    '''
    assert self._session is not None
    async with asyncio.timeout(self._connect_timeout_seconds):
      response = await self._session.get(self._upstream_url)
    async with response:
      if response.status != 200:
        raise CameraRefusedError(
          f'the printer answered HTTP {response.status}'
          + await _refusal_words(response)
        )
      if not response.content_type.startswith('multipart/'):
        raise CameraStreamError(
          f'the printer answered {response.content_type}, not an MJPEG stream'
        )
      logger.info('Camera: connected to %s', self._upstream_url)
      self._last_activity_at = time.monotonic()
      frames = read_frames(
        response.content.iter_any(), max_frame_bytes=self._max_frame_bytes
      )
      async with contextlib.aclosing(frames), self._waking_when_quiet():
        while True:
          try:
            async with asyncio.timeout(self._silence_seconds):
              jpeg = await anext(frames)
          except StopAsyncIteration:
            return
          except TimeoutError:
            raise CameraStreamError(
              f'no frame for {self._silence_seconds:g}s'
            ) from None
          await self._publish(jpeg)

  @contextlib.asynccontextmanager
  async def _waking_when_quiet(self) -> AsyncIterator[None]:
    '''While the body runs, watch this printer connection for quiet.'''
    if self._wake_camera is None:
      yield
      return
    watcher = asyncio.create_task(self._wake_when_quiet(), name='camera-mux-waker')
    try:
      yield
    finally:
      watcher.cancel()
      await asyncio.gather(watcher, return_exceptions=True)

  async def _wake_when_quiet(self) -> None:
    '''Switch the camera on, once, if this connection goes quiet while watched.

    A camera that is off looks like this from here: the connection is open
    and nothing arrives. Frames resume on the same connection once it is on.

    "Watched" includes a viewer that has already given up: a snapshot that
    waited a second and left still means someone wants the picture. With
    nobody looking since the last frame, the camera is left as it is.
    '''
    assert self._wake_camera is not None
    while True:
      quiet_for = time.monotonic() - self._last_activity_at
      looked_at = (
        self._viewer_count > 0 or self._last_viewer_at >= self._last_activity_at
      )
      if quiet_for >= self._wake_after_seconds and looked_at:
        break
      # Check again when the quiet could be long enough, or shortly, to
      # notice a viewer arriving.
      remaining = self._wake_after_seconds - quiet_for
      await asyncio.sleep(max(remaining, self._wake_after_seconds / 4))
    logger.info(
      'Camera: connected but no picture for %gs; switching the camera on',
      self._wake_after_seconds,
    )
    await self._call_wake()

  async def _wake_after_refusal(self, reason: str) -> bool:
    '''Switch the camera on after the printer refused the stream.

    A CC1 whose camera was switched off refuses the stream with the same
    answer it gives a fifth viewer, so the two cannot be told apart from
    here. Switching on a camera that is already on changes nothing, so it
    is tried on every refusal while someone is watching.

    True means connect again at once: the printer acknowledged, and this
    is the first refusal since the last picture. After that the normal
    retry waits apply, so a full printer is not hammered.
    '''
    if self._wake_camera is None or self._viewer_count == 0:
      return False
    first_refusal = not self._refused_since_last_frame
    self._refused_since_last_frame = True
    logger.info('Camera: %s; switching the camera on', reason)
    acknowledged = await self._call_wake()
    return bool(acknowledged) and first_refusal

  async def _call_wake(self) -> object:
    '''Run wake_camera; a failure there must never stop the reader.'''
    assert self._wake_camera is not None
    try:
      return await self._wake_camera()
    except Exception:
      logger.exception('Camera: switching the camera on failed')
      return None

  async def _publish(self, jpeg: bytes) -> None:
    self._frame_count += 1
    self._latest = Frame(self._frame_count, jpeg, time.monotonic())
    self._last_activity_at = self._latest.received_at
    if self._state != STATE_STREAMING:
      self._state = STATE_STREAMING
      self._backoff.reset()
      self._refused_since_last_frame = False
    async with self._frame_ready:
      self._frame_ready.notify_all()
