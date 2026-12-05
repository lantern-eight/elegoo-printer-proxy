'''Tests for camera sharing: the frame parser, retry timing, and the mux.

The mux tests run against FakePrinterCamera, a raw server that frames
MJPEG the way the real printers do and counts connections, so "many
viewers, one printer connection" is asserted rather than assumed.
'''

from __future__ import annotations

import asyncio
import contextlib

import pytest

from src.camera_mux import (
  CameraMux,
  CameraMuxStoppedError,
  CameraStreamError,
  RetryBackoff,
  TooManyViewersError,
  printer_camera_url,
  read_frames,
)
from tests.camera_fakes import (
  CC1_DIALECT,
  CC2_DIALECT,
  REFUSE,
  RESET,
  SILENT,
  STREAM,
  FakePrinterCamera,
  encode_part,
  jpeg_number,
  make_jpeg,
  wait_until,
)

# ------------------------------------------------------------------
# Helpers
# ------------------------------------------------------------------


async def _chunks(data: bytes, size: int):
  for start in range(0, len(data), size):
    yield data[start : start + size]


async def _parse(data: bytes, *, chunk_size: int = 4096, **options) -> list[bytes]:
  return [jpeg async for jpeg in read_frames(_chunks(data, chunk_size), **options)]


def _stream(count: int, *, delimiter: bytes, content_length: bool = True) -> bytes:
  return b''.join(
    encode_part(make_jpeg(number), delimiter=delimiter, content_length=content_length)
    for number in range(1, count + 1)
  )


@contextlib.asynccontextmanager
async def _running(camera: FakePrinterCamera, **options):
  '''Start a fake printer camera and a mux pointed at it; stop both after.'''
  await camera.start()
  settings = {
    'idle_close_seconds': 0.05,
    'silence_seconds': 0.2,
    'retry_initial_seconds': 0.01,
    'retry_max_seconds': 0.05,
  }
  settings.update(options)
  mux = CameraMux(camera.url, **settings)
  await mux.start()
  try:
    yield mux
  finally:
    await mux.stop()
    await camera.stop()


# ------------------------------------------------------------------
# Printer camera addresses
# ------------------------------------------------------------------


class TestPrinterCameraUrl:
  def test_cc2_stream_address(self):
    assert printer_camera_url('cc2', '192.168.1.50') == (
      'http://192.168.1.50:8080/?action=stream'
    )

  def test_cc1_stream_address(self):
    assert printer_camera_url('cc1', '192.168.1.60') == (
      'http://192.168.1.60:3031/video'
    )

  def test_unknown_printer_type_is_an_error(self):
    with pytest.raises(ValueError, match='auto'):
      printer_camera_url('auto', '192.168.1.60')


# ------------------------------------------------------------------
# Frame parser
# ------------------------------------------------------------------


class TestReadFrames:
  @pytest.mark.asyncio
  async def test_cc2_dialect(self):
    frames = await _parse(_stream(3, delimiter=CC2_DIALECT['delimiter']))
    assert [jpeg_number(jpeg) for jpeg in frames] == [1, 2, 3]

  @pytest.mark.asyncio
  async def test_cc1_dialect(self):
    frames = await _parse(_stream(3, delimiter=CC1_DIALECT['delimiter']))
    assert [jpeg_number(jpeg) for jpeg in frames] == [1, 2, 3]

  @pytest.mark.asyncio
  async def test_without_content_length_scans_to_the_next_delimiter(self):
    # The last part has no following delimiter, so it is never complete.
    data = _stream(3, delimiter=b'--frame', content_length=False)
    frames = await _parse(data)
    assert [jpeg_number(jpeg) for jpeg in frames] == [1, 2]

  @pytest.mark.asyncio
  @pytest.mark.parametrize('content_length', [True, False])
  async def test_frames_survive_any_chunking(self, content_length):
    data = _stream(4, delimiter=b'--frame', content_length=content_length)
    whole = await _parse(data, chunk_size=len(data))
    byte_by_byte = await _parse(data, chunk_size=1)
    assert byte_by_byte == whole
    assert len(whole) >= 3

  @pytest.mark.asyncio
  async def test_closing_delimiter_ends_the_stream(self):
    data = _stream(2, delimiter=b'--frame') + b'--frame--\r\n' + b'trailing junk'
    frames = await _parse(data)
    assert [jpeg_number(jpeg) for jpeg in frames] == [1, 2]

  @pytest.mark.asyncio
  async def test_blank_lines_before_a_part_are_skipped(self):
    data = b'\r\n\r\n' + _stream(1, delimiter=b'--frame')
    assert len(await _parse(data)) == 1

  @pytest.mark.asyncio
  async def test_header_names_are_case_insensitive(self):
    jpeg = make_jpeg(7)
    data = (
      b'--frame\r\ncontent-type: image/jpeg\r\n'
      + f'CONTENT-LENGTH: {len(jpeg)}\r\n\r\n'.encode()
      + jpeg
      + b'\r\n'
    )
    assert await _parse(data) == [jpeg]

  @pytest.mark.asyncio
  async def test_oversized_content_length_is_rejected(self):
    data = b'--frame\r\nContent-Type: image/jpeg\r\nContent-Length: 5000\r\n\r\n'
    with pytest.raises(CameraStreamError, match='5000'):
      await _parse(data + b'x' * 5000, max_frame_bytes=1000)

  @pytest.mark.asyncio
  async def test_oversized_frame_without_content_length_is_rejected(self):
    data = b'--frame\r\nContent-Type: image/jpeg\r\n\r\n\xff\xd8' + b'x' * 5000
    with pytest.raises(CameraStreamError, match='larger than'):
      await _parse(data, max_frame_bytes=1000)

  @pytest.mark.asyncio
  async def test_part_that_is_not_a_jpeg_is_rejected(self):
    data = b'--frame\r\nContent-Length: 4\r\n\r\nabcd\r\n'
    with pytest.raises(CameraStreamError, match='JPEG'):
      await _parse(data)

  @pytest.mark.asyncio
  async def test_stream_that_does_not_start_with_a_delimiter_is_rejected(self):
    with pytest.raises(CameraStreamError, match='delimiter'):
      await _parse(b'<html>not a camera</html>\r\n')

  @pytest.mark.asyncio
  async def test_bad_content_length_is_rejected(self):
    data = b'--frame\r\nContent-Length: lots\r\n\r\n'
    with pytest.raises(CameraStreamError, match='Content-Length'):
      await _parse(data)

  @pytest.mark.asyncio
  async def test_endless_header_line_is_rejected(self):
    with pytest.raises(CameraStreamError, match='line'):
      await _parse(b'--frame\r\n' + b'X' * 100_000)


# ------------------------------------------------------------------
# Retry timing
# ------------------------------------------------------------------


class TestRetryBackoff:
  def test_doubles_up_to_the_maximum(self):
    backoff = RetryBackoff(initial_seconds=2, maximum_seconds=10)
    assert [backoff.next_delay() for _ in range(5)] == [2, 4, 8, 10, 10]

  def test_reset_starts_over(self):
    backoff = RetryBackoff(initial_seconds=2, maximum_seconds=600)
    backoff.next_delay()
    backoff.next_delay()
    backoff.reset()
    assert backoff.next_delay() == 2

  def test_default_schedule_reaches_ten_minutes(self):
    backoff = RetryBackoff()
    delays = [backoff.next_delay() for _ in range(12)]
    assert delays[0] == 2
    assert delays[-1] == 600


# ------------------------------------------------------------------
# Sharing one printer connection
# ------------------------------------------------------------------


class TestSharing:
  @pytest.mark.asyncio
  async def test_no_printer_connection_until_someone_watches(self):
    camera = FakePrinterCamera()
    async with _running(camera) as mux:
      await asyncio.sleep(0.05)
      assert camera.connections_opened == 0
      assert mux.stats()['state'] == 'idle'
      assert not mux.upstream_open

  @pytest.mark.asyncio
  @pytest.mark.parametrize('dialect', [CC2_DIALECT, CC1_DIALECT])
  async def test_many_viewers_share_one_printer_connection(self, dialect):
    camera = FakePrinterCamera(dialect=dialect)
    async with (
      _running(camera) as mux,
      mux.viewer() as first,
      mux.viewer() as second,
      mux.viewer() as third,
    ):
      for viewer in (first, second, third):
        frame = await viewer.next_frame()
        assert jpeg_number(frame.jpeg) >= 1
      assert camera.connections_opened == 1
      assert camera.active_connections == 1
      assert mux.stats()['viewers'] == 3
      assert mux.stats()['state'] == 'streaming'
      assert mux.upstream_open

  @pytest.mark.asyncio
  async def test_viewer_gets_whole_frames_in_order(self):
    camera = FakePrinterCamera()
    async with _running(camera) as mux, mux.viewer() as viewer:
      numbers = [jpeg_number((await viewer.next_frame()).jpeg) for _ in range(5)]
    assert numbers == sorted(numbers)
    assert len(set(numbers)) == 5

  @pytest.mark.asyncio
  async def test_slow_viewer_skips_frames_and_does_not_hold_up_others(self):
    camera = FakePrinterCamera(frame_interval=0.002)
    async with _running(camera) as mux, mux.viewer() as fast, mux.viewer() as slow:
      first_slow = await slow.next_frame()
      fast_frames = [await fast.next_frame() for _ in range(20)]
      next_slow = await slow.next_frame()
    fast_numbers = [frame.sequence for frame in fast_frames]
    assert fast_numbers == sorted(set(fast_numbers))
    # The slow viewer jumped straight to a current frame instead of
    # replaying the twenty it missed.
    assert next_slow.sequence - first_slow.sequence >= 10

  @pytest.mark.asyncio
  async def test_late_viewer_starts_on_the_latest_frame_at_once(self):
    camera = FakePrinterCamera(frame_interval=10)  # one frame, then a long wait
    async with _running(camera, silence_seconds=30) as mux, mux.viewer() as early:
      first = await early.next_frame()
      async with mux.viewer() as late:
        async with asyncio.timeout(0.5):
          frame = await late.next_frame()
    assert frame.sequence == first.sequence

  @pytest.mark.asyncio
  async def test_stale_frame_is_not_served_to_a_new_viewer(self):
    camera = FakePrinterCamera(frame_interval=10)
    async with (
      _running(camera, silence_seconds=30, fresh_frame_seconds=0.02) as mux,
      mux.viewer() as early,
    ):
      await early.next_frame()
      await asyncio.sleep(0.05)
      async with mux.viewer() as late:
        with pytest.raises(TimeoutError):
          async with asyncio.timeout(0.1):
            await late.next_frame()

  @pytest.mark.asyncio
  async def test_too_many_viewers_are_turned_away(self):
    camera = FakePrinterCamera()
    async with _running(camera, max_viewers=2) as mux:
      async with mux.viewer(), mux.viewer():
        with pytest.raises(TooManyViewersError):
          async with mux.viewer():
            pass
      # A slot frees up when a viewer leaves.
      async with mux.viewer() as viewer:
        await viewer.next_frame()


# ------------------------------------------------------------------
# Closing the printer connection when nobody watches
# ------------------------------------------------------------------


class TestIdleClose:
  @pytest.mark.asyncio
  async def test_closes_after_the_last_viewer_leaves(self):
    camera = FakePrinterCamera()
    async with _running(camera, idle_close_seconds=0.05) as mux:
      async with mux.viewer() as viewer:
        await viewer.next_frame()
      assert mux.upstream_open  # still inside the quiet period
      await wait_until(
        lambda: camera.active_connections == 0, message='printer connection closed'
      )
      await wait_until(lambda: mux.stats()['state'] == 'idle', message='idle state')
      assert not mux.upstream_open

  @pytest.mark.asyncio
  async def test_returning_viewer_reuses_the_connection(self):
    camera = FakePrinterCamera()
    async with _running(camera, idle_close_seconds=0.2) as mux:
      for _ in range(3):
        async with mux.viewer() as viewer:
          await viewer.next_frame()
        await asyncio.sleep(0.02)
      assert camera.connections_opened == 1

  @pytest.mark.asyncio
  async def test_never_keeps_the_connection_open(self):
    camera = FakePrinterCamera()
    async with _running(camera, idle_close_seconds=None) as mux:
      async with mux.viewer() as viewer:
        await viewer.next_frame()
      await asyncio.sleep(0.15)
      assert camera.active_connections == 1
      assert mux.upstream_open

  @pytest.mark.asyncio
  async def test_zero_closes_at_once(self):
    camera = FakePrinterCamera()
    async with _running(camera, idle_close_seconds=0) as mux:
      async with mux.viewer() as viewer:
        await viewer.next_frame()
      await wait_until(
        lambda: camera.active_connections == 0, message='printer connection closed'
      )

  @pytest.mark.asyncio
  async def test_reopens_for_the_next_viewer(self):
    camera = FakePrinterCamera()
    async with _running(camera, idle_close_seconds=0.02) as mux:
      async with mux.viewer() as viewer:
        await viewer.next_frame()
      await wait_until(lambda: camera.active_connections == 0, message='closed')
      async with mux.viewer() as viewer:
        # The first frame may be the one cached before the close; the second
        # can only come from a new printer connection.
        await viewer.next_frame()
        await viewer.next_frame()
      assert camera.connections_opened == 2


# ------------------------------------------------------------------
# Snapshots
# ------------------------------------------------------------------


class TestLatestFrame:
  @pytest.mark.asyncio
  async def test_returns_a_frame_and_opens_the_connection_itself(self):
    camera = FakePrinterCamera()
    async with _running(camera) as mux:
      frame = await mux.latest_frame(wait_seconds=1)
      assert frame is not None
      assert jpeg_number(frame.jpeg) >= 1

  @pytest.mark.asyncio
  async def test_polling_shares_one_connection(self):
    camera = FakePrinterCamera()
    async with _running(camera, idle_close_seconds=0.2) as mux:
      for _ in range(5):
        assert await mux.latest_frame(wait_seconds=1) is not None
        await asyncio.sleep(0.02)
      assert camera.connections_opened == 1

  @pytest.mark.asyncio
  async def test_returns_none_when_the_printer_sends_nothing(self):
    camera = FakePrinterCamera(behavior=SILENT)
    async with _running(camera, silence_seconds=30) as mux:
      assert await mux.latest_frame(wait_seconds=0.1) is None
      assert mux.stats()['viewers'] == 0


# ------------------------------------------------------------------
# Recovering from a printer that misbehaves
# ------------------------------------------------------------------


class TestRecovery:
  @pytest.mark.asyncio
  async def test_silent_printer_is_reconnected_and_the_viewer_stays(self):
    camera = FakePrinterCamera()
    camera.script = [SILENT]
    async with _running(camera, silence_seconds=0.05) as mux, mux.viewer() as viewer:
      async with asyncio.timeout(2):
        frame = await viewer.next_frame()
      assert jpeg_number(frame.jpeg) >= 1
      assert camera.connections_opened == 2
      assert mux.stats()['reconnects'] == 1

  @pytest.mark.asyncio
  @pytest.mark.parametrize('first_answer', [REFUSE, RESET])
  async def test_full_printer_is_retried(self, first_answer):
    camera = FakePrinterCamera()
    camera.script = [first_answer, first_answer]
    async with _running(camera) as mux, mux.viewer() as viewer:
      async with asyncio.timeout(2):
        await viewer.next_frame()
      assert camera.connections_opened == 3

  @pytest.mark.asyncio
  async def test_dropped_stream_resumes_for_the_same_viewer(self):
    camera = FakePrinterCamera()
    camera.frames_per_connection = 3
    async with _running(camera) as mux, mux.viewer() as viewer:
      async with asyncio.timeout(2):
        numbers = [jpeg_number((await viewer.next_frame()).jpeg) for _ in range(8)]
      assert numbers == sorted(set(numbers))
      assert camera.connections_opened >= 3

  @pytest.mark.asyncio
  async def test_unreachable_printer_keeps_the_viewer_waiting(self):
    camera = FakePrinterCamera()
    await camera.start()
    url = camera.url
    await camera.stop()  # nothing listens on this port now
    mux = CameraMux(url, retry_initial_seconds=0.01, retry_max_seconds=0.02)
    await mux.start()
    try:
      async with mux.viewer() as viewer:
        with pytest.raises(TimeoutError):
          async with asyncio.timeout(0.15):
            await viewer.next_frame()
        assert mux.stats()['reconnects'] >= 2
        assert mux.stats()['state'] in ('connecting', 'waiting_to_retry')
    finally:
      await mux.stop()

  @pytest.mark.asyncio
  async def test_retry_waits_grow_while_the_printer_stays_down(self):
    camera = FakePrinterCamera(behavior=REFUSE)
    async with (
      _running(camera, retry_initial_seconds=0.02, retry_max_seconds=10) as mux,
      mux.viewer(),
    ):
      await asyncio.sleep(0.5)
      # 0.02 + 0.04 + 0.08 + 0.16 + 0.32 = 0.62 s of waiting: a fixed 0.02 s
      # wait would have made about 25 attempts by now.
      assert camera.connections_opened <= 6

  @pytest.mark.asyncio
  async def test_a_frame_resets_the_retry_wait(self):
    camera = FakePrinterCamera()
    camera.script = [REFUSE, REFUSE, REFUSE, STREAM, REFUSE]
    camera.frames_per_connection = 1
    async with (
      _running(camera, retry_initial_seconds=0.02, retry_max_seconds=10) as mux,
      mux.viewer() as viewer,
    ):
      async with asyncio.timeout(2):
        await viewer.next_frame()
      opened = camera.connections_opened
      # After a good frame the next failure waits the initial 0.02 s again,
      # not the 0.16 s the earlier failures had built up to.
      await wait_until(
        lambda: camera.connections_opened >= opened + 2,
        within_seconds=0.12,
        message='quick retry after a good frame',
      )

  @pytest.mark.asyncio
  async def test_failure_with_nobody_watching_does_not_reconnect(self):
    camera = FakePrinterCamera()
    camera.frames_per_connection = 2
    async with _running(camera, idle_close_seconds=5) as mux:
      async with mux.viewer() as viewer:
        await viewer.next_frame()
      await wait_until(lambda: camera.active_connections == 0, message='stream ended')
      await asyncio.sleep(0.1)
      assert camera.connections_opened == 1
      assert mux.stats()['state'] == 'idle'

  @pytest.mark.asyncio
  async def test_new_viewer_cuts_a_long_retry_wait_short(self):
    camera = FakePrinterCamera()
    camera.script = [REFUSE]
    async with (
      _running(
        camera,
        retry_initial_seconds=30,
        retry_max_seconds=30,
        viewer_retry_spacing_seconds=0.05,
      ) as mux,
      mux.viewer() as waiting,
    ):
      await wait_until(
        lambda: mux.stats()['state'] == 'waiting_to_retry', message='retry wait'
      )
      await asyncio.sleep(0.06)
      async with mux.viewer():
        async with asyncio.timeout(1):
          await waiting.next_frame()

  @pytest.mark.asyncio
  async def test_new_viewers_cannot_hammer_a_printer_that_is_down(self):
    camera = FakePrinterCamera(behavior=REFUSE)
    async with (
      _running(
        camera,
        retry_initial_seconds=30,
        retry_max_seconds=30,
        viewer_retry_spacing_seconds=30,
      ) as mux,
      mux.viewer(),
    ):
      await wait_until(
        lambda: mux.stats()['state'] == 'waiting_to_retry', message='retry wait'
      )
      for _ in range(5):
        async with mux.viewer():
          await asyncio.sleep(0.01)
      assert camera.connections_opened == 1

  @pytest.mark.asyncio
  async def test_printer_that_serves_a_web_page_is_treated_as_a_failure(self):
    async def serve_html(reader, writer):
      await reader.readuntil(b'\r\n\r\n')
      writer.write(
        b'HTTP/1.1 200 OK\r\nContent-Type: text/html\r\nContent-Length: 4\r\n\r\nhtml'
      )
      await writer.drain()
      writer.close()

    server = await asyncio.start_server(serve_html, '127.0.0.1', 0)
    port = server.sockets[0].getsockname()[1]
    mux = CameraMux(f'http://127.0.0.1:{port}/', retry_initial_seconds=0.01)
    await mux.start()
    try:
      assert await mux.latest_frame(wait_seconds=0.1) is None
      assert mux.stats()['frames'] == 0
    finally:
      await mux.stop()
      server.close()
      await server.wait_closed()


# ------------------------------------------------------------------
# Start, stop, stats
# ------------------------------------------------------------------


class TestLifecycle:
  @pytest.mark.asyncio
  async def test_stop_releases_waiting_viewers(self):
    camera = FakePrinterCamera(behavior=SILENT)
    async with _running(camera, silence_seconds=30) as mux:

      async def watch():
        async with mux.viewer() as viewer:
          await viewer.next_frame()

      task = asyncio.create_task(watch())
      await wait_until(lambda: mux.stats()['viewers'] == 1, message='viewer joined')
      await mux.stop()
      with pytest.raises(CameraMuxStoppedError):
        async with asyncio.timeout(1):
          await task
      assert camera.active_connections == 0 or await _settles(camera)

  @pytest.mark.asyncio
  async def test_viewer_after_stop_is_refused(self):
    camera = FakePrinterCamera()
    async with _running(camera) as mux:
      await mux.stop()
      with pytest.raises(CameraMuxStoppedError):
        async with mux.viewer():
          pass

  @pytest.mark.asyncio
  async def test_viewer_before_start_is_refused(self):
    mux = CameraMux('http://127.0.0.1:1/')
    with pytest.raises(CameraMuxStoppedError):
      async with mux.viewer():
        pass

  @pytest.mark.asyncio
  async def test_stop_twice_is_harmless(self):
    camera = FakePrinterCamera()
    async with _running(camera) as mux:
      await mux.stop()
      await mux.stop()

  @pytest.mark.asyncio
  async def test_stats_before_any_frame(self):
    camera = FakePrinterCamera()
    async with _running(camera) as mux:
      assert mux.stats() == {
        'state': 'idle',
        'viewers': 0,
        'frames': 0,
        'reconnects': 0,
        'last_frame_age_seconds': None,
      }

  @pytest.mark.asyncio
  async def test_stats_while_streaming(self):
    camera = FakePrinterCamera()
    async with _running(camera) as mux, mux.viewer() as viewer:
      await viewer.next_frame()
      stats = mux.stats()
      assert stats['state'] == 'streaming'
      assert stats['viewers'] == 1
      assert stats['frames'] >= 1
      assert 0 <= stats['last_frame_age_seconds'] < 1


async def _settles(camera: FakePrinterCamera) -> bool:
  await wait_until(lambda: camera.active_connections == 0, message='connection closed')
  return True


# ------------------------------------------------------------------
# Switching on a camera that is off
# ------------------------------------------------------------------


class TestWakingTheCamera:
  '''A CC1's camera is off after power-on: it answers and sends no frames.

  Measured on firmware V1.4.49: frames start, on the connection already
  open, as soon as a client sends the "camera on" command. The mux does not
  know how to send it; it is given a `wake_camera` callable that does.
  '''

  @staticmethod
  def _waker(camera: FakePrinterCamera, *, works: bool = True):
    calls = []

    async def wake() -> bool:
      calls.append(camera.connections_opened)
      if works:
        camera.awake = True
      return True  # the printer acknowledged, whether or not it helped

    return wake, calls

  @pytest.mark.asyncio
  async def test_camera_that_is_off_is_switched_on(self):
    camera = FakePrinterCamera()
    camera.awake = False
    wake, calls = self._waker(camera)
    async with (
      _running(
        camera, silence_seconds=30, wake_camera=wake, wake_after_seconds=0.03
      ) as mux,
      mux.viewer() as viewer,
    ):
      async with asyncio.timeout(2):
        await viewer.next_frame()
      assert len(calls) == 1
      # The picture starts on the connection that was already open.
      assert camera.connections_opened == 1
      assert mux.stats()['reconnects'] == 0

  @pytest.mark.asyncio
  async def test_camera_that_is_sending_is_left_alone(self):
    camera = FakePrinterCamera()
    wake, calls = self._waker(camera)
    async with (
      _running(camera, wake_camera=wake, wake_after_seconds=0.03) as mux,
      mux.viewer() as viewer,
    ):
      async with asyncio.timeout(2):
        for _ in range(30):
          await viewer.next_frame()
      assert calls == []

  @pytest.mark.asyncio
  async def test_camera_switched_off_while_streaming_is_switched_back_on(self):
    # A client that reaches the printer directly can still switch it off.
    camera = FakePrinterCamera()
    wake, calls = self._waker(camera)
    async with (
      _running(
        camera, silence_seconds=30, wake_camera=wake, wake_after_seconds=0.03
      ) as mux,
      mux.viewer() as viewer,
    ):
      async with asyncio.timeout(2):
        await viewer.next_frame()
      camera.awake = False
      await wait_until(lambda: len(calls) == 1, message='the wake')
      async with asyncio.timeout(2):
        await viewer.next_frame()
        await viewer.next_frame()
      assert camera.connections_opened == 1

  @pytest.mark.asyncio
  async def test_asks_once_per_connection(self):
    camera = FakePrinterCamera()
    camera.awake = False
    wake, calls = self._waker(camera, works=False)
    async with (
      _running(
        camera, silence_seconds=30, wake_camera=wake, wake_after_seconds=0.02
      ) as mux,
      mux.viewer(),
    ):
      await wait_until(lambda: len(calls) == 1, message='the wake')
      await asyncio.sleep(0.2)
      assert len(calls) == 1

  @pytest.mark.asyncio
  async def test_asks_again_on_the_next_connection(self):
    camera = FakePrinterCamera()
    camera.awake = False
    wake, calls = self._waker(camera, works=False)
    async with (
      _running(
        camera, silence_seconds=0.1, wake_camera=wake, wake_after_seconds=0.02
      ) as mux,
      mux.viewer(),
    ):
      await wait_until(lambda: len(calls) >= 3, message='three wakes')
      # One per connection, each on a connection of its own.
      assert calls == sorted(set(calls))

  @pytest.mark.asyncio
  async def test_wake_that_fails_does_not_stop_the_stream(self):
    camera = FakePrinterCamera()
    camera.awake = False
    calls = []

    async def wake() -> None:
      calls.append(1)
      raise RuntimeError('the printer would not listen')

    async with (
      _running(
        camera, silence_seconds=30, wake_camera=wake, wake_after_seconds=0.02
      ) as mux,
      mux.viewer() as viewer,
    ):
      await wait_until(lambda: len(calls) == 1, message='the wake')
      camera.awake = True  # someone else switches it on
      async with asyncio.timeout(2):
        await viewer.next_frame()

  @pytest.mark.asyncio
  async def test_nobody_watching_means_the_camera_is_left_off(self):
    camera = FakePrinterCamera()
    wake, calls = self._waker(camera)
    async with _running(
      camera,
      idle_close_seconds=30,
      silence_seconds=30,
      fresh_frame_seconds=0.01,
      wake_camera=wake,
      wake_after_seconds=0.02,
    ) as mux:
      async with mux.viewer() as viewer, asyncio.timeout(2):
        await viewer.next_frame()
      await asyncio.sleep(0.05)  # frames keep arriving after the viewer left
      camera.awake = False
      await asyncio.sleep(0.2)
      assert calls == []
      # The next viewer brings it back.
      async with mux.viewer() as viewer, asyncio.timeout(2):
        await viewer.next_frame()
      assert len(calls) == 1

  @pytest.mark.asyncio
  async def test_snapshot_of_a_camera_that_is_off_gets_its_picture(self):
    camera = FakePrinterCamera()
    camera.awake = False
    wake, calls = self._waker(camera)
    async with _running(
      camera, silence_seconds=30, wake_camera=wake, wake_after_seconds=0.03
    ) as mux:
      frame = await mux.latest_frame(wait_seconds=2)
      assert frame is not None
      assert len(calls) == 1

  @pytest.mark.asyncio
  async def test_short_look_that_gave_up_still_switches_the_camera_on(self):
    # A detector polling with a short wait leaves before the wake is due.
    # Without this its every poll would time out, for as long as it polls.
    camera = FakePrinterCamera()
    camera.awake = False
    wake, calls = self._waker(camera)
    async with _running(
      camera,
      idle_close_seconds=30,
      silence_seconds=30,
      wake_camera=wake,
      wake_after_seconds=0.1,
    ) as mux:
      assert await mux.latest_frame(wait_seconds=0.01) is None
      assert calls == []
      await wait_until(lambda: len(calls) == 1, message='the wake')
      assert await mux.latest_frame(wait_seconds=2) is not None

  @pytest.mark.asyncio
  async def test_camera_that_refuses_because_it_is_off_is_switched_on(self):
    # After a client switched it off, a CC1 answers the stream with HTTP 500.
    camera = FakePrinterCamera()
    camera.awake = False
    camera.refuses_when_off = True
    wake, calls = self._waker(camera)
    # A long first retry wait: only connecting again at once can pass.
    async with (
      _running(camera, retry_initial_seconds=30, wake_camera=wake) as mux,
      mux.viewer() as viewer,
    ):
      async with asyncio.timeout(2):
        await viewer.next_frame()
      assert len(calls) == 1
      assert camera.connections_opened == 2
      assert mux.stats()['reconnects'] == 0

  @pytest.mark.asyncio
  async def test_snapshot_of_a_camera_that_refuses_gets_its_picture(self):
    camera = FakePrinterCamera()
    camera.awake = False
    camera.refuses_when_off = True
    wake, calls = self._waker(camera)
    async with _running(camera, retry_initial_seconds=30, wake_camera=wake) as mux:
      assert await mux.latest_frame(wait_seconds=2) is not None
      assert len(calls) == 1

  @pytest.mark.asyncio
  async def test_refusal_that_switching_on_does_not_cure_backs_off(self):
    # A full printer gives the same answer, and no command frees a place.
    camera = FakePrinterCamera(behavior=REFUSE)
    wake, calls = self._waker(camera, works=False)
    async with (
      _running(camera, retry_initial_seconds=30, wake_camera=wake) as mux,
      mux.viewer(),
    ):
      await wait_until(
        lambda: mux.stats()['state'] == 'waiting_to_retry', message='the backoff'
      )
      await asyncio.sleep(0.1)
      # One try at once after the first wake, then the normal waits.
      assert camera.connections_opened == 2
      assert mux.stats()['reconnects'] == 1

  @pytest.mark.asyncio
  async def test_keeps_trying_to_switch_on_while_refused(self):
    camera = FakePrinterCamera(behavior=REFUSE)
    wake, calls = self._waker(camera, works=False)
    async with (
      _running(camera, wake_camera=wake) as mux,
      mux.viewer() as viewer,
    ):
      await wait_until(lambda: len(calls) >= 4, message='four wakes')
      # At most one per attempt: the retry waits set the pace.
      assert len(calls) <= camera.connections_opened
      camera.behavior = STREAM
      async with asyncio.timeout(2):
        await viewer.next_frame()

  @pytest.mark.asyncio
  async def test_wake_that_was_not_acknowledged_waits_before_retrying(self):
    camera = FakePrinterCamera(behavior=REFUSE)
    calls = []

    async def wake() -> bool:
      calls.append(1)
      return False

    async with (
      _running(camera, retry_initial_seconds=30, wake_camera=wake) as mux,
      mux.viewer(),
    ):
      await wait_until(
        lambda: mux.stats()['state'] == 'waiting_to_retry', message='the backoff'
      )
      assert camera.connections_opened == 1
      assert calls == [1]

  @pytest.mark.asyncio
  async def test_says_whether_it_can_wake_the_camera(self):
    camera = FakePrinterCamera()
    wake, _calls = self._waker(camera)
    async with _running(camera, wake_camera=wake) as mux:
      assert mux.wakes_camera is True
    async with _running(FakePrinterCamera()) as mux:
      assert mux.wakes_camera is False


class TestFailureReasons:
  @pytest.mark.asyncio
  async def test_refusal_is_reported_in_the_printer_s_own_words(self, caplog):
    camera = FakePrinterCamera(behavior=REFUSE)
    async with _running(camera) as mux, mux.viewer():
      await wait_until(lambda: mux.stats()['reconnects'] >= 1, message='a retry')
    assert 'the printer answered HTTP 500 (camera not ready)' in caplog.text

  @pytest.mark.asyncio
  async def test_silence_is_reported_as_silence(self, caplog):
    camera = FakePrinterCamera(behavior=SILENT)
    async with _running(camera, silence_seconds=0.05) as mux, mux.viewer():
      await wait_until(lambda: mux.stats()['reconnects'] >= 1, message='a retry')
    assert 'no frame for 0.05s' in caplog.text

  @pytest.mark.asyncio
  async def test_printer_that_does_not_answer_is_not_reported_as_silence(self, caplog):
    # The fake accepts the connection and never answers the request.
    async def hold(reader, writer):
      await reader.read()
      writer.close()

    server = await asyncio.start_server(hold, '127.0.0.1', 0)
    port = server.sockets[0].getsockname()[1]
    mux = CameraMux(
      f'http://127.0.0.1:{port}/video',
      silence_seconds=30,
      retry_initial_seconds=0.01,
      connect_timeout_seconds=0.05,
    )
    await mux.start()
    try:
      async with mux.viewer():
        await wait_until(lambda: mux.stats()['reconnects'] >= 1, message='a retry')
    finally:
      await mux.stop()
      server.close()
      await server.wait_closed()
    assert 'did not answer' in caplog.text
    assert 'no frame for' not in caplog.text
