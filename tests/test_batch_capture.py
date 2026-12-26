# tests/test_batch_capture.py
import math
import os
import sys
from collections import deque

import cv2
import numpy as np
import pytest

import golf_swing_analyzer as gsa
import run_analyzer
from swing_detection import MotionAnalyzer, SwingDetector
from test_swing_detection import _FakeCam, _synthetic_frames


def _batch_analyzer(tmp_path, **attrs):
    """__new__-built instance with the batch state run()/save hooks need."""
    ana = gsa.GolfSwingAnalyzer.__new__(gsa.GolfSwingAnalyzer)
    ana.fps = 30
    ana.output_dir = str(tmp_path)
    ana.roi_box = (100, 100, 300, 200)
    ana.screen_width = 1280
    ana.batch_total = 0
    ana.batch_dir = None
    ana.swings_saved = 0
    ana.saved_paths = []
    ana.recording_frames1 = []
    ana.recording_frames2 = []
    ana.is_recording = False  # _begin_swing_recording reads it
    ana.post_roll_remaining = 0  # _begin sets it; _advance reads it
    ana.idle_timeout_s = 900.0  # spec backstop; tests may override
    for k, v in attrs.items():
        setattr(ana, k, v)
    return ana


def test_save_hook_names_sequentially_and_counts(tmp_path):
    sess = tmp_path / "batch_x"
    sess.mkdir()
    ana = _batch_analyzer(tmp_path, batch_dir=str(sess), batch_total=5)
    frame = np.full((480, 640, 3), 100, np.uint8)
    ana.recording_frames1 = [frame] * 3
    ana.recording_frames2 = [frame] * 3
    ana.save_swing_video()
    ana.save_swing_video()
    assert sorted(p.name for p in sess.glob("*.mp4")) == ["swing_01.mp4", "swing_02.mp4"]
    assert ana.swings_saved == 2
    assert ana.saved_paths == [str(sess / "swing_01.mp4"), str(sess / "swing_02.mp4")]


def test_counter_not_incremented_by_unsaved_event(tmp_path):
    # A burst fires an event, but the post-roll never completes inside the
    # stream: the counter must stay 0 and no file appear.
    sess = tmp_path / "batch_y"
    sess.mkdir()
    ana = _batch_analyzer(tmp_path, batch_dir=str(sess), batch_total=5,
                          post_motion_frames=100000)
    ana.buffer1 = deque(maxlen=150)
    ana.buffer2 = deque(maxlen=150)
    ana.motion = MotionAnalyzer()
    ana.detector = SwingDetector(fps=30)
    ana.events = []
    ana.is_recording = False
    ana.current_frame1 = None
    ana.current_frame2 = None
    ana.frame_count = 0
    ana.cap1 = _FakeCam(_synthetic_frames(np.random.default_rng(1)))
    ana.cap2 = _FakeCam(_synthetic_frames(np.random.default_rng(2)))
    for _ in range(330):
        ana.process_frame()
    assert len(ana.events) == 1
    assert ana.swings_saved == 0
    assert list(sess.glob("*.mp4")) == []


def test_make_batch_dir_unique_on_collision(tmp_path):
    ana = _batch_analyzer(tmp_path)
    d1 = ana._make_batch_dir()
    assert os.path.basename(d1).startswith("batch_")
    d2 = ana._make_batch_dir()  # same second (or next): must differ
    assert d2 != d1
    assert os.path.isdir(d2)


def test_finish_session_writes_paths_txt(tmp_path, capsys):
    sess = tmp_path / "batch_z"
    sess.mkdir()
    paths = [str(sess / "swing_01.mp4"), str(sess / "swing_02.mp4")]
    ana = _batch_analyzer(tmp_path, batch_dir=str(sess), batch_total=5,
                          saved_paths=list(paths))
    ana._finish_session()
    out = capsys.readouterr().out
    assert "2/5 clips captured" in out
    assert (sess / "paths.txt").read_text().splitlines() == paths


def test_batch_rejects_no_display(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["run_analyzer.py", "--batch", "5", "--no-display"])
    with pytest.raises(SystemExit) as exc:
        run_analyzer.main()
    assert exc.value.code == 2


def test_batch_rejects_zero(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["run_analyzer.py", "--batch", "0"])
    with pytest.raises(SystemExit) as exc:
        run_analyzer.main()
    assert exc.value.code == 2


def _pipeline_analyzer(tmp_path, **attrs):
    """Batch state + the detector/motion/buffer pieces the loop needs."""
    ana = _batch_analyzer(tmp_path, **attrs)
    ana.motion = MotionAnalyzer()
    ana.detector = SwingDetector(fps=30)
    ana.events = []
    ana.buffer1 = deque(maxlen=150)
    ana.buffer2 = deque(maxlen=150)
    ana.current_frame1 = None
    ana.current_frame2 = None
    ana.frame_count = 0
    ana.last_epoch_frame_count = 0
    ana.metrics_writer = None
    # run() prints these before anything else; __new__-built instances need
    # them too (the brief's helper omitted them -> AttributeError at the
    # "Monitoring cameras" print).
    ana.camera1_id = 0
    ana.camera2_id = 1
    # _begin_swing_recording reads post_motion_frames directly; without it
    # the first event in the run-loop test raises AttributeError.
    ana.post_motion_frames = 60  # int(fps * post_swing_seconds=2)
    return ana


def _three_burst_frames(seed):
    """660-frame 640x480 stream with bursts at frames 200-229, 400-429 and
    600-629. 170-frame gaps clear SwingDetector's 3 s default cooldown
    (90 frames at 30 fps).

    Quiet frames carry per-frame 0/1 noise, exactly like _synthetic_frames:
    without it their energy is exactly 0, the detector's rolling baseline is
    0, and the quiet-gap credit that arms burst start can never accumulate
    (smoothed < k2*baseline is impossible at baseline 0, and quiet frames
    reset quiet_run instead) -> zero events, no clips.

    Each burst also sweeps the square's center along a 110 px-radius arc
    (centered (300, 240)), so the blob centroid traces a club-path-like arc:
    the resulting spread (~135 px) sits inside the [104, 166] px band the
    compactness gates derive from the 640x480 frame diagonal. A fixed blob
    would now be rejected as in-place motion, not a swing.
    """
    rng = np.random.default_rng(seed)
    base = np.full((480, 640, 3), 100, np.int16)
    for i in range(660):
        frame = base + rng.integers(0, 2, (480, 640, 3), np.int16)
        if 200 <= i < 230 or 400 <= i < 430 or 600 <= i < 630:
            start = 200 if i < 330 else (400 if i < 530 else 600)
            a = (i - start) * 2 * math.pi / 30
            cx = int(round(300 + 110 * math.cos(a)))
            cy = int(round(240 + 110 * math.sin(a)))
            frame[cy - 100:cy + 100, cx - 100:cx + 100] = 64 if i % 2 == 0 else 224
        yield frame.astype(np.uint8)


def _clock(monkeypatch, start=0.0):
    """Deterministic monotonic clock; advance via clock['t']."""
    clock = {"t": float(start)}
    monkeypatch.setattr(gsa.time, "monotonic", lambda: clock["t"])
    return clock


def test_batch_stop_reason(monkeypatch, tmp_path):
    ana = _batch_analyzer(tmp_path, batch_total=5, idle_timeout_s=900.0)
    clock = _clock(monkeypatch)
    ana._last_detection_time = 0.0
    assert ana._batch_stop_reason() is None
    clock["t"] = 890.0
    assert ana._batch_stop_reason() is None
    clock["t"] = 901.0
    assert ana._batch_stop_reason() == "idle"
    ana.swings_saved = 5
    clock["t"] = 100000.0
    assert ana._batch_stop_reason() == "complete"  # complete wins over idle


def test_idle_clock_resets_on_detection_event(monkeypatch, tmp_path):
    # Spec: the idle clock resets on every detection event -- NOT on saved
    # clips -- so an actively swinging user is never timed out.
    ana = _pipeline_analyzer(tmp_path)
    clock = _clock(monkeypatch)
    ana._last_detection_time = None
    # Burst centroids sweep a 220 px-radius arc (clears the 190 px fallback
    # floor for shapeless feeds); quiet frames rest at the arc center --
    # an in-place pivot no longer counts as a swing.
    for i in range(200):
        ana._process_motion(0.1, centroid=(300, 200))
    assert ana._last_detection_time is None  # no event yet
    clock["t"] = 100.0
    for j in range(30):
        a = j * 2 * math.pi / 30
        ana._process_motion(2.5, centroid=(300 + 220 * math.cos(a),
                                           200 + 220 * math.sin(a)))
    clock["t"] = 200.0
    for i in range(30):
        ana._process_motion(0.1, centroid=(300, 200))  # burst closes -> event
    assert len(ana.events) == 1
    assert ana._last_detection_time == 200.0


def test_run_auto_stops_after_n_clips(monkeypatch, tmp_path):
    # Fake caps, patched GUI, no initialize_cameras: the REAL run() loop
    # must stop after batch_total clips even though the stream carries a
    # third burst (broken auto-stop would save three). duration is a
    # no-hang backstop, not the expected exit: the finite stream ends by
    # itself (reads -> False -> break). 60 s because Windows-class
    # hardware processes the 660-frame stream in ~13 s (Defender,
    # VideoWriter), and a 10 s backstop raced clip 2 there.
    ana = _pipeline_analyzer(tmp_path)
    sess = tmp_path / "batch_run"
    sess.mkdir()
    ana.batch_total = 2
    ana.batch_dir = str(sess)
    ana.idle_timeout_s = 900.0
    ana.initialize_cameras = lambda: None
    ana._make_batch_dir = lambda: str(sess)
    monkeypatch.setattr(cv2, "imshow", lambda *a, **k: None)
    monkeypatch.setattr(cv2, "waitKey", lambda *a: 0)
    monkeypatch.setattr(cv2, "destroyAllWindows", lambda: None)
    ana.cap1 = _FakeCam(_three_burst_frames(3))
    ana.cap2 = _FakeCam(_three_burst_frames(4))
    ana.run(display=True, duration=60)
    assert sorted(p.name for p in sess.glob("*.mp4")) == ["swing_01.mp4", "swing_02.mp4"]
    assert (sess / "paths.txt").exists()