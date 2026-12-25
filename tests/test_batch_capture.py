# tests/test_batch_capture.py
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