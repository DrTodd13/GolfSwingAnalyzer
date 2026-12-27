import itertools
import json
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


# --- Task 1: key-action mapping ---

def test_capture_key_action_maps_s_n_q():
    ana = gsa.GolfSwingAnalyzer.__new__(gsa.GolfSwingAnalyzer)
    assert ana._capture_key_action(ord('s')) == 'good'
    assert ana._capture_key_action(ord('n')) == 'bad'
    assert ana._capture_key_action(ord('q')) == 'quit'


def test_capture_key_action_ignores_other_keys():
    ana = gsa.GolfSwingAnalyzer.__new__(gsa.GolfSwingAnalyzer)
    assert ana._capture_key_action(27) is None   # ESC
    assert ana._capture_key_action(ord('x')) is None
    assert ana._capture_key_action(-1) is None   # no key (waitKey returns -1)


# --- Task 2: capture clip lifecycle ---

def _capture_analyzer(tmp_path, **attrs):
    """__new__-built instance with the capture state the methods need."""
    ana = gsa.GolfSwingAnalyzer.__new__(gsa.GolfSwingAnalyzer)
    ana.fps = 30
    ana.output_dir = str(tmp_path)
    ana.roi_box = (100, 100, 300, 200)
    ana.screen_width = 1280
    ana.buffer1 = deque(maxlen=90)
    ana.buffer2 = deque(maxlen=90)
    ana.current_frame1 = None
    ana.current_frame2 = None
    ana.recording_frames1 = []
    ana.recording_frames2 = []
    ana.frame_count = 0
    ana.capture_dir = None
    ana.capture_good = 0
    ana.capture_bad = 0
    ana.is_capturing = False
    ana.capture_label = None
    ana.capture_post_remaining = 0
    ana._capture_start_frame = None
    ana._capture_end_frame = None
    # Pipeline pieces process_frame() touches even with detect=False: motion
    # runs every frame (energy + centroid feed the metrics sidecar), and
    # cleanup() reads is_recording. detector/events/metrics are unused on the
    # detect=False path but make this a complete instance -- it mirrors
    # _pipeline_analyzer in test_batch_capture.py.
    ana.motion = MotionAnalyzer()
    ana.detector = SwingDetector(fps=30)
    ana.events = []
    ana.metrics_writer = None
    ana.last_epoch_frame_count = 0
    ana.camera1_id = 0
    ana.camera2_id = 1
    ana.is_recording = False
    ana.post_motion_frames = 60
    for k, v in attrs.items():
        setattr(ana, k, v)
    return ana


def test_make_capture_dir_unique_on_collision(tmp_path):
    ana = _capture_analyzer(tmp_path)
    d1 = ana._make_capture_dir()
    assert os.path.basename(d1).startswith("capture_")
    d2 = ana._make_capture_dir()  # same second: must differ
    assert d2 != d1 and os.path.isdir(d2)


def test_capture_begin_trims_partial_buffer(tmp_path):
    # Buffer holds only 30 frames (< the 60-frame 2s pre-roll): the clip
    # saves what exists instead of crashing or writing empty.
    ana = _capture_analyzer(tmp_path)
    sess = ana._make_capture_dir()
    ana.capture_dir = sess
    frame = np.full((480, 640, 3), 100, np.uint8)
    ana.buffer1 = deque([frame] * 30, maxlen=90)
    ana.buffer2 = deque([frame] * 30, maxlen=90)
    ana.frame_count = 30
    ana._capture_begin("good")
    assert ana.is_capturing
    assert len(ana.recording_frames1) == 30  # all available pre-roll


def test_capture_begin_ignored_while_capturing(tmp_path):
    ana = _capture_analyzer(tmp_path)
    frame = np.full((480, 640, 3), 100, np.uint8)
    ana.buffer1 = deque([frame] * 60, maxlen=90)
    ana.buffer2 = deque([frame] * 60, maxlen=90)
    ana._capture_begin("good")
    first = list(ana.recording_frames1)
    ana._capture_begin("bad")  # double-tap during post-roll
    assert ana.capture_label == "good"  # still the first label
    assert ana.recording_frames1 == first  # no second snapshot


def test_save_capture_clip_counts_and_labels(tmp_path):
    ana = _capture_analyzer(tmp_path)
    sess = ana._make_capture_dir()
    ana.capture_dir = sess
    frame = np.full((480, 640, 3), 100, np.uint8)
    ana.recording_frames1 = [frame] * 150
    ana.recording_frames2 = [frame] * 150
    ana.capture_label = "good"
    ana._save_capture_clip()
    ana.capture_label = "bad"
    ana._save_capture_clip()
    ana.capture_label = "good"
    ana._save_capture_clip()
    assert sorted(os.path.basename(p) for p in os.listdir(sess) if p.endswith(".mp4")) \
        == ["bad_01.mp4", "good_01.mp4", "good_02.mp4"]
    lines = [json.loads(l) for l in open(os.path.join(sess, "labels.jsonl"))]
    assert [r["label"] for r in lines] == ["good", "bad", "good"]
    assert [r["file"] for r in lines] == ["good_01.mp4", "bad_01.mp4", "good_02.mp4"]
    assert all(r["frames"] == 150 for r in lines)


# --- Task 3: run_capture loop + --capture CLI ---

def _scripted_waitkey(trigger_at, key=ord('s')):
    """cv2.waitKey stand-in: return `key` on iteration `trigger_at`, else 0.

    The counter advances once per waitKey() call -- once per loop iteration --
    so the trigger fires on a deterministic iteration regardless of wall clock.
    """
    state = {"i": 0}

    def _waitkey(*args, **kwargs):
        i = state["i"]
        state["i"] = i + 1
        return key if i == trigger_at else 0

    return _waitkey


def test_run_capture_saves_labeled_clips(tmp_path, monkeypatch):
    # The REAL run_capture loop, fake caps, patched GUI: a single 's' at
    # iteration 80 must save a 150-frame clip (2 s pre-roll + 3 s post-roll at
    # 30 fps), label it in labels.jsonl, and stream a per-frame features.jsonl
    # sidecar.
    ana = _capture_analyzer(tmp_path)
    monkeypatch.setattr(ana, "initialize_cameras", lambda: None)
    monkeypatch.setattr(cv2, "imshow", lambda *a, **k: None)
    monkeypatch.setattr(cv2, "destroyAllWindows", lambda: None)
    monkeypatch.setattr(cv2, "waitKey", _scripted_waitkey(trigger_at=80))
    ana.cap1 = _FakeCam(_synthetic_frames(np.random.default_rng(7)))
    ana.cap2 = _FakeCam(_synthetic_frames(np.random.default_rng(8)))

    ana.run_capture()

    clips = sorted(p for p in os.listdir(ana.capture_dir) if p.endswith(".mp4"))
    assert clips == ["good_01.mp4"]
    labels = [json.loads(line)
              for line in open(os.path.join(ana.capture_dir, "labels.jsonl"))]
    assert len(labels) == 1
    rec = labels[0]
    assert rec["label"] == "good"
    assert rec["frames"] == 150  # 60 pre-roll + 90 post-roll at 30 fps
    feats = [json.loads(line)
             for line in open(os.path.join(ana.capture_dir, "features.jsonl"))]
    assert feats[:5] and all("energy" in f for f in feats[:5])


def test_run_capture_saves_partial_clip_on_stream_end(tmp_path, monkeypatch):
    # A finite stream ending mid post-roll (19 advances done, 71 remaining) must
    # still save its partial clip from the finally block instead of dropping it.
    ana = _capture_analyzer(tmp_path)
    monkeypatch.setattr(ana, "initialize_cameras", lambda: None)
    monkeypatch.setattr(cv2, "imshow", lambda *a, **k: None)
    monkeypatch.setattr(cv2, "destroyAllWindows", lambda: None)
    monkeypatch.setattr(cv2, "waitKey", _scripted_waitkey(trigger_at=80))
    ana.cap1 = _FakeCam(itertools.islice(
        _synthetic_frames(np.random.default_rng(9)), 100))
    ana.cap2 = _FakeCam(itertools.islice(
        _synthetic_frames(np.random.default_rng(9)), 100))

    ana.run_capture()

    clips = sorted(p for p in os.listdir(ana.capture_dir) if p.endswith(".mp4"))
    assert len(clips) == 1  # partial clip saved in finally


def test_capture_rejects_no_display(monkeypatch):
    # --capture forces a live status overlay, so it must refuse --no-display.
    # NOTE: before the flag existed this also exits 2 (argparse rejects an
    # unknown argument), so it is a regression guard rather than a RED test;
    # the two run_capture tests above are the ones that fail first.
    monkeypatch.setattr(sys, "argv", ["run_analyzer.py", "--capture", "--no-display"])
    with pytest.raises(SystemExit) as exc:
        run_analyzer.main()
    assert exc.value.code == 2


def test_capture_rejects_batch(monkeypatch):
    # --batch's automatic N-swing recording is a different mode from manual
    # labeling; the combination must be rejected, not silently drop the batch
    # intent (dispatch would run capture and ignore --batch).
    monkeypatch.setattr(sys, "argv", ["run_analyzer.py", "--capture", "--batch", "20"])
    with pytest.raises(SystemExit) as exc:
        run_analyzer.main()
    assert exc.value.code == 2


def test_capture_rejects_metrics(monkeypatch):
    # run_capture overwrites the injected metrics_writer with its own
    # features.jsonl in the capture dir, so a user-supplied --metrics path would
    # be silently discarded; reject the combination instead.
    monkeypatch.setattr(sys, "argv", ["run_analyzer.py", "--capture", "--metrics", "f.jsonl"])
    with pytest.raises(SystemExit) as exc:
        run_analyzer.main()
    assert exc.value.code == 2