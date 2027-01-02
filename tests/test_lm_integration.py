# tests/test_lm_integration.py
"""Seam integration: the LM client is the sole clip trigger in LM mode.

These tests build the analyzer via __new__ (skipping camera/GUI init) and feed
a fake launch-monitor queue, mirroring the headless-test convention already
used in test_metrics_writer.py.
"""
import queue
import time
from collections import deque

import numpy as np
import sc4pro_protocol as sc4

from golf_swing_analyzer import GolfSwingAnalyzer
from swing_detection import MotionAnalyzer, SwingDetector
from voicecaddie_lm import ShotInfo


class _FakeLM:
    """Stands in for VoiceCaddieLM: a queue the test feeds."""

    def __init__(self):
        self.shot_queue = queue.Queue()
        self.stopped = False
        self.club = 0          # mirrors VoiceCaddieLM's driver default (W1)

    def start(self):
        pass

    def stop(self):
        # cleanup() calls this; the real client stops its BLE thread.
        self.stopped = True


class _OneFrameCam:
    """A cap that yields exactly one frame then reports end-of-stream."""

    def __init__(self, frame):
        self._f = frame

    def read(self):
        f = self._f
        self._f = None
        return (True, f) if f is not None else (False, None)

    def release(self):
        pass


def _analyzer(tmp_path, lm_client=None):
    ana = GolfSwingAnalyzer.__new__(GolfSwingAnalyzer)
    ana.fps = 30
    ana.buffer_seconds = 3
    ana.output_dir = str(tmp_path)
    ana.recording_frames1 = []
    ana.recording_frames2 = []
    ana.is_recording = False
    ana.post_motion_frames = 60
    ana.post_roll_remaining = 0
    ana.buffer1 = deque(maxlen=90)
    ana.buffer2 = deque(maxlen=90)
    ana.motion = MotionAnalyzer()
    ana.detector = SwingDetector(fps=30)
    ana.events = []
    ana.metrics_writer = None
    ana._last_detection_time = None
    ana._last_centroid = None
    ana.frame_count = 0
    ana.lm_client = lm_client
    ana._pending_lm_metrics = None
    ana._pending_lm_source = "video"
    # combine_frames_side_by_side (called by save_swing_video) reads these;
    # Task 4's tests never saved a clip, so they were unset until Task 5.
    ana.roi_box = (0, 0, 640, 480)   # pixel ROI rect
    ana.screen_width = 1280          # combined-width target
    for _ in range(5):
        ana.buffer1.append(np.full((480, 640, 3), 100, np.uint8))
        ana.buffer2.append(np.full((480, 640, 3), 100, np.uint8))
    return ana


def _lm_shot(age_s=0.0):
    return ShotInfo(ball_hit=True, arrival=time.monotonic() - age_s,
                    metrics={"ball_speed": 142.0}, shot_id="S")


def test_lm_shot_triggers_recording(tmp_path):
    lm = _FakeLM()
    ana = _analyzer(tmp_path, lm_client=lm)
    lm.shot_queue.put(_lm_shot())
    started = ana._drain_lm_shots()
    assert started is True
    assert ana.is_recording is True
    assert len(ana.recording_frames1) == 5   # buffer snapshot as pre-roll
    assert ana.events and ana.events[-1].confidence == 1.0


def test_video_detector_not_run_in_lm_mode(tmp_path, monkeypatch):
    lm = _FakeLM()
    ana = _analyzer(tmp_path, lm_client=lm)
    called = {"n": 0}
    orig = ana.detector.update
    ana.detector.update = lambda *a, **k: (called.__setitem__("n",
        called["n"] + 1), orig(*a, **k))[1]
    frame = np.full((480, 640, 3), 100, np.uint8)
    # Drive process_frame with the fake cap; only the LM branch should run.
    # Two SEPARATE cameras: sharing one instance would make the second read()
    # return (False, None), so process_frame bails before the detection seam
    # and the test would pass without exercising the LM branch at all.
    ana.cap1 = _OneFrameCam(frame)
    ana.cap2 = _OneFrameCam(frame)
    ana.process_frame(detect=True)
    assert called["n"] == 0   # video detector untouched in LM mode
    ana.cleanup()


def test_stale_shot_discarded(tmp_path):
    lm = _FakeLM()
    ana = _analyzer(tmp_path, lm_client=lm)
    lm.shot_queue.put(_lm_shot(age_s=10.0))   # arrival 10 s ago > buffer 3 s
    started = ana._drain_lm_shots()
    assert started is False
    assert ana.is_recording is False
    assert ana.events == []


def test_lm_mode_records_nothing_without_shots(tmp_path):
    lm = _FakeLM()
    ana = _analyzer(tmp_path, lm_client=lm)
    assert ana._drain_lm_shots() is False
    assert ana.is_recording is False

def test_second_shot_during_recording_keeps_first_clip_overlay(tmp_path):
    # Review Important #1 regression: a second ball-struck shot arriving during
    # the first clip's post-roll must not overwrite the in-progress clip's
    # overlay metrics. Before the fix _drain_lm_shots set _pending_lm_metrics on
    # every accepted shot, so the saved clip carried the SECOND ball's numbers.
    lm = _FakeLM()
    ana = _analyzer(tmp_path, lm_client=lm)
    lm.shot_queue.put(ShotInfo(ball_hit=True, arrival=time.monotonic(),
                               metrics={"ball_speed": 142.0}, shot_id="A"))
    assert ana._drain_lm_shots() is True          # shot 1 starts the clip
    assert ana.is_recording is True
    assert ana._pending_lm_metrics == {"ball_speed": 142.0}
    # Shot 2 arrives while clip 1 is still recording (post-roll window).
    lm.shot_queue.put(ShotInfo(ball_hit=True, arrival=time.monotonic(),
                               metrics={"ball_speed": 99.0}, shot_id="B"))
    started = ana._drain_lm_shots()
    assert started is False                        # no second clip mid-recording
    # The in-progress clip's overlay still holds shot 1's metrics, not shot 2's.
    assert ana._pending_lm_metrics == {"ball_speed": 142.0}

def test_compose_clip_frame_adds_text_panel(tmp_path):
    # Saved-clip layout: [text panel | camera1 | camera0]. The metrics render
    # in a dedicated left column so they never cover the cameras.
    from golf_swing_analyzer import lm_overlay_lines
    ana = _analyzer(tmp_path)
    f1 = np.full((480, 640, 3), 100, np.uint8)
    f2 = np.full((480, 640, 3), 100, np.uint8)
    lines = lm_overlay_lines({"year": 2026, "month": 12, "day": 31,
                              "hour": 17, "minute": 39, "second": 17,
                              "ball_speed": 142.3, "carry": 250})
    out = ana._compose_clip_frame(f1, f2, lines)
    plain = ana.combine_frames_side_by_side(f1, f2)
    # Panel + shrunk cameras still total the screen width.
    assert out.shape[1] == ana.screen_width
    # Leftmost column is the black panel (not camera content), and the panel
    # carries text brighter than the 100-gray cameras.
    assert out[:, 0].max() == 0
    assert plain[:, 0].max() == 100
    assert out.max() > 100


def test_save_video_clears_pending_metrics(tmp_path):
    ana = _analyzer(tmp_path)
    ana._pending_lm_metrics = {"ball_speed": 142.0}
    ana.recording_frames1 = [np.full((480, 640, 3), 100, np.uint8)]
    ana.recording_frames2 = [np.full((480, 640, 3), 100, np.uint8)]
    ana.save_swing_video()
    assert ana._pending_lm_metrics is None       # consumed
    # list(...) not the bare generator: a generator is always truthy, so the
    # bare form would pass even if no clip were written.
    # tmp_path is the Path _analyzer stringifies into ana.output_dir; save
    # writes the clip there. (ana.output_dir is a str, so it has no .glob.)
    assert list(tmp_path.glob("swing_*.mp4"))  # clip written

# CLI flag acceptance. Parser-level, not main(): main() opens cameras and
# would be flaky in CI. build_parser() is the extracted helper (Task 6).
def test_lm_flag_accepted():
    from run_analyzer import build_parser
    args = build_parser().parse_args(
        ["--lm", "--no-display", "--duration", "0.1"])
    assert args.lm is True


def test_lm_address_accepted():
    from run_analyzer import build_parser
    args = build_parser().parse_args(
        ["--lm", "--lm-address", "e0:53:70:5e:20:e6",
         "--no-display", "--duration", "0.1"])
    assert args.lm is True
    assert args.lm_address == "e0:53:70:5e:20:e6"


def test_format_shot_timestamp_pm():
    # The device clock is 24-hour (the host syncs it via time.localtime),
    # so 17:00 must render as 5:.. PM.
    from golf_swing_analyzer import format_shot_timestamp
    metrics = {"year": 2026, "month": 12, "day": 31, "hour": 17,
               "minute": 39, "second": 17}
    assert format_shot_timestamp(metrics) == "12/31/2026 5:39:17 PM"


def test_format_shot_timestamp_am_noon_and_midnight():
    from golf_swing_analyzer import format_shot_timestamp
    # Morning: single-digit month/day/minute are zero-padded.
    assert format_shot_timestamp(
        {"year": 2026, "month": 1, "day": 5, "hour": 9,
         "minute": 5, "second": 7}) == "01/05/2026 9:05:07 AM"
    # Noon is 12 PM; midnight is 12 AM.
    assert format_shot_timestamp(
        {"year": 2026, "month": 12, "day": 31, "hour": 12,
         "minute": 0, "second": 0}) == "12/31/2026 12:00:00 PM"
    assert format_shot_timestamp(
        {"year": 2026, "month": 12, "day": 31, "hour": 0,
         "minute": 0, "second": 0}) == "12/31/2026 12:00:00 AM"


def test_overlay_lines_collapses_datetime_into_one_line():
    from golf_swing_analyzer import lm_overlay_lines
    metrics = {"year": 2026, "month": 12, "day": 31, "hour": 17,
               "minute": 39, "second": 17, "ball_speed": 142.3}
    lines = lm_overlay_lines(metrics)
    # The timestamp is a single leading line ...
    assert lines[0] == "12/31/2026 5:39:17 PM"
    assert "ball_speed_mph: 318.3" in lines
    # ... and the six date/time fields are not drawn separately.
    date_prefixes = ("year:", "month:", "day:", "hour:", "minute:", "second:")
    for line in lines:
        assert not line.startswith(date_prefixes)


def test_overlay_lines_without_datetime_unchanged():
    # Backward compatibility: metrics without the seq=1 date fields render
    # every key as before (no timestamp line).
    from golf_swing_analyzer import lm_overlay_lines
    assert lm_overlay_lines({"ball_speed": 142.3, "carry": 250}) == \
        ["ball_speed_mph: 318.3", "carry: 250"]


def test_overlay_lines_hides_unknown_and_tail():
    # unknown1 (an uninterpreted metadata byte) and tail (telemetry bytes;
    # both seq=5 and seq=6 emit a "tail" key, so the driver's merge keeps a
    # single tail) carry no user-facing meaning and must not render.
    from golf_swing_analyzer import lm_overlay_lines
    metrics = {"year": 2026, "month": 12, "day": 31, "hour": 17,
               "minute": 39, "second": 17, "unknown1": 0, "tail": "aabbcc",
               "ball_speed": 142.3}
    lines = lm_overlay_lines(metrics)
    assert lines[0] == "12/31/2026 5:39:17 PM"
    assert "ball_speed_mph: 318.3" in lines
    assert not any(line.startswith("unknown1:") for line in lines)
    assert not any(line.startswith("tail:") for line in lines)


def test_overlay_lines_converts_units():
    # SC4 Pro reports ball/club speed in m/s and apex in meters (manufacturer
    # FAQ + raw garage log: 59.589 m/s = 133 mph). The overlay converts to
    # mph / ft and suffixes the label with the unit.
    from golf_swing_analyzer import lm_overlay_lines
    metrics = {"ball_speed": 59.589, "club_speed": 44.477, "apex": 34.890}
    lines = lm_overlay_lines(metrics)
    assert "ball_speed_mph: 133.3" in lines
    assert "club_speed_mph: 99.5" in lines
    assert "apex_ft: 114.5" in lines


def test_overlay_lines_renders_club_name():
    # The clip panel used to print the raw ClubType byte ('club: 12'); it must
    # print the golf name instead (the user's example: code 12 -> '4-iron').
    # These representatives cover every naming class: driver, wood, hybrid,
    # iron, wedge and putter.
    from golf_swing_analyzer import lm_overlay_lines
    for code, name in ((0, "driver"), (3, "5-wood"), (6, "3-hybrid"),
                       (12, "4-iron"), (18, "pitching wedge"),
                       (19, "gap wedge"), (20, "sand wedge"),
                       (21, "lob wedge"), (22, "putter")):
        assert lm_overlay_lines({"club": code}) == [f"club: {name}"]
    # An out-of-range byte must not crash the overlay: fall back to the bare
    # code rather than raising inside clip saving.
    assert lm_overlay_lines({"club": 99}) == ["club: 99"]


def test_overlay_lines_hides_atmospheric_and_config_fields():
    # pressure_hpa / temperature_c / is_metric are atmospheric/config metadata,
    # not shot performance: they must not render on the clip.
    from golf_swing_analyzer import lm_overlay_lines
    metrics = {"ball_speed": 59.589, "pressure_hpa": 1013.0,
               "temperature_c": 22.0, "is_metric": False}
    lines = lm_overlay_lines(metrics)
    assert "ball_speed_mph: 133.3" in lines
    assert not any(line.startswith("pressure_hpa:") for line in lines)
    assert not any(line.startswith("temperature_c:") for line in lines)
    assert not any(line.startswith("is_metric:") for line in lines)


def test_compose_clip_frame_without_lines_is_plain_pair(tmp_path):
    # No launch-monitor metrics: the saved frame is the plain side-by-side
    # pair, so video-mode clips are unaffected by the panel layout.
    ana = _analyzer(tmp_path)
    f1 = np.full((480, 640, 3), 100, np.uint8)
    f2 = np.full((480, 640, 3), 100, np.uint8)
    out = ana._compose_clip_frame(f1, f2, [])
    assert np.array_equal(out, ana.combine_frames_side_by_side(f1, f2))


def test_run_draws_club_status_and_owns_window(tmp_path, monkeypatch):
    # The run() glue: with an LM client and a display, the club window is
    # created and updated each iteration, the status line carries the
    # selected club, and cleanup() closes the window.
    import cv2
    import golf_swing_analyzer as gsa
    from test_swing_detection import _FakeCam, _synthetic_frames
    import itertools

    lm = _FakeLM()
    lm.club = int(sc4.ClubType.I3)
    ana = _analyzer(tmp_path, lm_client=lm)
    ana.batch_total = 0
    ana.camera1_id = 0
    ana.camera2_id = 1
    ana.last_epoch_frame_count = 0
    ana.initialize_cameras = lambda: None

    wins = []

    class _FakeClubWindow:
        def __init__(self, lm, on_quit=None):
            self.lm = lm
            self.on_quit = on_quit  # quit button callback (may be None in tests)
            self.closed = False
            wins.append(self)

        def close(self):
            self.closed = True

    texts = []
    monkeypatch.setattr(gsa, "tk", object())   # hermetic: glue test, not real tkinter
    monkeypatch.setattr(gsa, "ClubWindow", _FakeClubWindow)
    monkeypatch.setattr(cv2, "putText",
                        lambda img, text, *a, **k: texts.append(text))
    monkeypatch.setattr(cv2, "imshow", lambda *a, **k: None)
    monkeypatch.setattr(cv2, "waitKey", lambda *a: 0)
    monkeypatch.setattr(cv2, "destroyAllWindows", lambda *a, **k: None)
    ana.cap1 = _FakeCam(itertools.islice(_synthetic_frames(np.random.default_rng(11)), 10))
    ana.cap2 = _FakeCam(itertools.islice(_synthetic_frames(np.random.default_rng(12)), 10))

    ana.run(display=True, duration=60)

    assert len(wins) == 1 and wins[0].lm is lm   # window built from the LM client
    assert wins[0].closed is True                # cleanup() closed it
    assert ana.club_window is None               # and cleared
    assert any("I3 (Iron)" in t for t in texts)  # status carries the club


def test_run_headless_with_lm_does_not_create_window(tmp_path, monkeypatch):
    # Review Focus #4: --lm with no display must not build a club window and
    # must not crash; the LM client is still started and stopped.
    import cv2
    import golf_swing_analyzer as gsa
    from test_swing_detection import _FakeCam, _synthetic_frames
    import itertools

    lm = _FakeLM()
    ana = _analyzer(tmp_path, lm_client=lm)
    ana.batch_total = 0
    ana.camera1_id = 0
    ana.camera2_id = 1
    ana.last_epoch_frame_count = 0
    ana.initialize_cameras = lambda: None

    built = []
    monkeypatch.setattr(gsa, "ClubWindow", lambda lm: built.append(lm))
    monkeypatch.setattr(cv2, "destroyAllWindows", lambda *a, **k: None)
    ana.cap1 = _FakeCam(itertools.islice(_synthetic_frames(np.random.default_rng(13)), 10))
    ana.cap2 = _FakeCam(itertools.islice(_synthetic_frames(np.random.default_rng(14)), 10))

    ana.run(display=False, duration=60)

    assert built == []          # no window headless
    assert lm.stopped           # cleanup() stopped the LM client