import json
import os
from collections import deque

import numpy as np

import golf_swing_analyzer as gsa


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