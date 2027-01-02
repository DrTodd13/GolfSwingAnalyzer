"""
Golf Swing Analyzer
Main module for detecting and recording golf swings from dual camera setup.
"""

import cv2
import numpy as np
from collections import deque
from datetime import datetime
import os
import json
import queue
import time
import threading
from swing_detection import MotionAnalyzer, FrameMotion, SwingDetector, SwingEvent
from metrics_writer import MetricsWriter
from club_window import ClubWindow, club_label, club_name
try:
    import tkinter as tk
except ImportError:
    # Headless environments (CI, servers without python3-tk) lack tkinter;
    # detection and clip saving don't need a display, so degrade instead of
    # failing at import (the __init__ below falls back to a width).
    tk = None

# Garage backstop: stop a batch session that sees no detection event for
# this long. Spec decision: 15 minutes; overridable via self.idle_timeout_s.
IDLE_TIMEOUT_SECONDS = 15 * 60

# How long _read_frame waits for the threaded slow camera's FIRST frame
# before treating the read as failed. One frame period at the slowest
# supported rate is ~100 ms, so 2 s is generous, and the wait is paid at
# most once (after the first park the Event stays set).
_SLOW_FIRST_FRAME_TIMEOUT = 2.0

# Manual capture mode: how much footage to keep around the labeled keypress.
# The ring buffer holds BUFFER_SECONDS of history, so a 2 s pre-roll
# fits without a config change; the post-roll is longer to capture the
# follow-through and settle after the swing.
CAPTURE_PRE_ROLL_SECONDS = 2
CAPTURE_POST_ROLL_SECONDS = 3


def _measure_sustained_fps(capture: cv2.VideoCapture, duration_s: float = 1.0) -> float:
    """Measure the camera's actual frame delivery rate.

    CAP_PROP_FPS readback is useless (returns 1000 after set(..., 1000)),
    so the only truth is the delivery rate: read() blocks until a frame is
    available, so counting frames over a perf_counter wall-clock window
    gives the rate the camera actually sustains.
    """
    t0 = time.perf_counter()
    count = 0
    while time.perf_counter() < t0 + duration_s:
        ok, _ = capture.read()
        if not ok:
            break
        count += 1
    elapsed = time.perf_counter() - t0
    return count / elapsed if elapsed > 0 else 0.0


def _best_probe(results: list[tuple[tuple[int, int], float]]) -> tuple[tuple[int, int], float]:
    """Highest sustained fps wins; tie -> larger frame (more detection detail)."""
    return max(results, key=lambda r: (r[1], r[0][0] * r[0][1]))


def _probe_resolution_fps(camera_id: int,
                          target_resolution: tuple[int, int]) -> tuple[cv2.VideoCapture, tuple[tuple[int, int], float]] | None:
    """Probe camera `camera_id` for its best (resolution, sustained fps) mode.

    Tries the config target first, then 1280x720: frame rate takes
    precedence over resolution, and the alt exists because laptop webcams
    often deliver a lower fps at the config target. Returns the LIVE
    capture already set to the winning mode, plus the measurement -- or
    None if no candidate applied.

    Every candidate is tested on a FRESH capture, and set() is never
    called on a capture that has already streamed. That is a hard
    constraint on this machine, not a style choice: MSMF (the Windows
    laptop's driver) permanently breaks a capture when its resolution is
    reconfigured mid-stream -- the failed stream selection (4x "initStream
    Failed to select stream 0" warnings) leaves the frame buffers
    inconsistent, and every subsequent read() dies with a Mat step
    assertion regardless of settle time (measured: diag6 -- retries at
    0.25 s, 0.5 s and 1.0 s all crashed identically). The capture handed
    back to the caller has therefore only ever streamed at the mode it
    reports, so the delivered frames match the reported resolution.
    """
    candidates = [target_resolution]
    if (1280, 720) != target_resolution:
        candidates.append((1280, 720))
    results = []
    live = None        # capture currently open, streaming a probed mode
    live_mode = None   # resolution `live` is set to (None when live is None)
    for w, h in candidates:
        if live is not None:
            live.release()
            live = None
            live_mode = None
        cap = cv2.VideoCapture(camera_id)
        if not cap.isOpened():
            continue
        cap.set(cv2.CAP_PROP_FRAME_WIDTH, w)
        cap.set(cv2.CAP_PROP_FRAME_HEIGHT, h)
        try:
            ok, _ = cap.read()  # one frame applies the mode and verifies it
        except cv2.error:
            ok = False  # driver refused the mode; treat like a failed read
        if not ok:
            cap.release()
            continue
        fps = _measure_sustained_fps(cap, duration_s=1.0)
        if fps <= 0:
            cap.release()
            continue
        results.append(((w, h), fps))
        live = cap
        live_mode = (w, h)
    if not results:
        return None
    best = _best_probe(results)
    if live_mode != best[0]:
        # The winning mode was probed on an earlier candidate whose capture
        # was released; reopen once at that mode instead of reconfiguring
        # the streaming one (mid-stream set() is the crash above).
        if live is not None:
            live.release()
        live = cv2.VideoCapture(camera_id)
        if not live.isOpened():
            return None
        live.set(cv2.CAP_PROP_FRAME_WIDTH, best[0][0])
        live.set(cv2.CAP_PROP_FRAME_HEIGHT, best[0][1])
        try:
            ok, _ = live.read()
        except cv2.error:
            ok = False
        if not ok:
            live.release()
            return None
    return live, best


def format_shot_timestamp(metrics):
    """Format the SC4 Pro shot timestamp as 'MM/DD/YYYY h:mm:ss AM/PM'.

    The device clock is 24-hour (the host syncs it via time.localtime()), so
    an hour of 17 must render as 5:.. PM. Month/day/minute/second are
    zero-padded; the hour is not, matching the common 12-hour rendering.
    Reads the seq=1 metadata keys year/month/day/hour/minute/second.
    """
    hour = metrics["hour"]
    ampm = "AM" if hour < 12 else "PM"
    hour12 = hour % 12
    if hour12 == 0:
        hour12 = 12
    return (f"{metrics['month']:02d}/{metrics['day']:02d}/{metrics['year']} "
            f"{hour12}:{metrics['minute']:02d}:{metrics['second']:02d} {ampm}")


# Overlay-hidden fields: telemetry/mystery bytes plus device/atmospheric
# metadata with no user-facing meaning on a clip.
#   - tail: both the seq=5 (ShotDirection) and seq=6 (ShotSpinDetails)
#     sub-packets emit a "tail" key, so the driver's merge keeps only the last
#     (seq=6).
#   - unknown1: an uninterpreted metadata byte.
#   - pressure_hpa / temperature_c / is_metric: atmospheric and config
#     metadata (seq=1/2), not shot performance.
OVERLAY_HIDDEN_FIELDS = {"unknown1", "tail", "pressure_hpa",
                        "temperature_c", "is_metric"}

# Display unit conversion. The SC4 Pro reports ball/club speed in m/s and apex
# height in meters (manufacturer: distance in yards, speeds m/s, apex meters —
# confirmed against the raw garage log: ball_speed 59.6 m/s = 133 mph, smash
# factor 1.34). The overlay scales the two speed fields to mph and apex to
# feet so the numbers read naturally, and suffixes the label with the unit.
OVERLAY_UNIT_CONVERSION = {
    "ball_speed": (2.23694, "_mph"),   # 1 m/s = 2.23694 mph
    "club_speed": (2.23694, "_mph"),
    "apex": (3.28084, "_ft"),          # 1 m = 3.28084 ft
}


def lm_overlay_lines(metrics):
    """Build the clip-overlay display lines from a decoded-metrics dict.

    The six seq=1 date/time fields (year..second) collapse into a single
    leading 'MM/DD/YYYY h:mm:ss AM/PM' timestamp line; every other key renders
    as 'key: value' (floats to one decimal, others via str()). Keys listed in
    OVERLAY_HIDDEN_FIELDS are skipped; keys in OVERLAY_UNIT_CONVERSION are
    scaled to mph/ft and get a unit-suffixed label. The raw 'club' byte renders
    via club_name() as its golf name ('4-iron'), not the integer code. Returns
    [] for empty metrics. If the date fields are not all present, they render
    as ordinary
    'key: value' lines (no timestamp), so callers without seq=1 metadata are
    unaffected.
    """
    if not metrics:
        return []
    dt_keys = ("year", "month", "day", "hour", "minute", "second")
    has_all_dt = all(key in metrics for key in dt_keys)
    lines = []
    if has_all_dt:
        lines.append(format_shot_timestamp(metrics))
    for key, value in metrics.items():
        if key in OVERLAY_HIDDEN_FIELDS:
            continue  # telemetry/mystery bytes: not shown on the clip
        if has_all_dt and key in dt_keys:
            continue  # already collapsed into the timestamp line
        if key == "club":
            # The device reports the club as a raw ClubType byte; show its
            # golf name so the clip reads without decoding it by hand.
            value = club_name(value)
        conversion = OVERLAY_UNIT_CONVERSION.get(key)
        if conversion is not None:
            multiplier, suffix = conversion
            value = value * multiplier
            key = key + suffix
        text = (f"{key}: {value:.1f}" if isinstance(value, float)
                else f"{key}: {value}")
        lines.append(text)
    return lines


# Saved-clip overlay panel: a fixed metrics column to the LEFT of the two
# camera frames, so the launch-monitor text never covers the swing. Scale and
# margins are tuned so up to ~17 lines fit the (shrunk) camera height on a
# typical 1366-wide screen.
_LM_PANEL_FONT = cv2.FONT_HERSHEY_SIMPLEX
_LM_PANEL_SCALE = 0.5
_LM_PANEL_THICKNESS = 1
_LM_PANEL_PAD = 8          # horizontal padding inside the panel
_LM_PANEL_MARGIN = 6       # vertical margin above the first / below the last line
_LM_PANEL_MAX_STEP = 26    # cap line spacing so a tall panel doesn't over-space


class GolfSwingAnalyzer:
    """
    Monitors two cameras and detects golf swings.
    When a swing is detected, creates a side-by-side video clip.
    """
    # Fallback centroid for frames whose extraction failed, or for the
    # headless test seam that feeds energy without a real frame. Class-level
    # so instances built via __new__ (integration tests) get it without
    # __init__ running.
    _last_centroid = (0, 0)
    # Optional JSONL metrics sink (metrics_writer.MetricsWriter); None
    # disables logging. Class-level default so __new__-built test instances
    # don't AttributeError when a method checks it before __init__ ran.
    metrics_writer = None
    # Launch-monitor client (voicecaddie_lm.VoiceCaddieLM); None disables LM
    # mode, where video motion detection drives recording instead. Class-level
    # default so __new__-built test instances don't AttributeError when
    # process_frame/run check it before __init__ ran.
    lm_client = None
    # Per-shot LM payload for the clip overlay. _drain_lm_shots sets these on
    # each accepted shot; save_swing_video consumes (clears) _pending_lm_metrics.
    # Class-level defaults so __new__-built test instances that reach
    # save_swing_video don't AttributeError before __init__ ran.
    _pending_lm_metrics = None
    _pending_lm_source = "video"
    # Batch-capture defaults (Task 2). Class-level so __new__-built test
    # instances get them without __init__ running, matching the convention
    # above. Invariant: batch_dir is not None => saved_paths is a list
    # (only run()/tests set both together).
    batch_total = 0
    batch_dir = None
    swings_saved = 0
    saved_paths = None
    
    def __init__(self, camera1_id=0, camera2_id=1, output_dir="output", 
                 buffer_seconds=5, cooldown_seconds=3, motion_threshold=500,
                 fps=30, resolution_camera1=(640, 480), resolution_camera2=(640, 480), 
                 post_swing_seconds=2, batch_count=0, roi_box=(0.5, 0.8, 0.05, 0.1), downscale_factor=0.3,
                 metrics_writer=None, lm_client=None):
#                 post_swing_seconds=2, roi_box=(int((640/2)-80),int(480-150),int((640/2)+80),int(480 - 1)), downscale_factor=0.3):
#                 post_swing_seconds=2, roi_box=(int((640/2)-35),int(480-100),int((640/2)+35),int(480 - 30)), downscale_factor=0.3):
        """
        Initialize the Golf Swing Analyzer.
        
        Args:
            camera1_id: ID of the first camera (front view)
            camera2_id: ID of the second camera (back view)
            output_dir: Directory to save video clips
            buffer_seconds: Seconds of video to keep in buffer before swing detection
            cooldown_seconds: Seconds to wait after detecting a swing before detecting next
            motion_threshold: Threshold for motion detection (lower = more sensitive)
            fps: Frames per second for capture and output
            resolution_camera1: Tuple of (width, height) for camera 1 resolution
            resolution_camera2: Tuple of (width, height) for camera 2 resolution
            post_swing_seconds: Seconds to record after motion stops
            batch_count: Number of swings to capture in batch mode (0 =
                unlimited legacy monitoring; >=1 arms a per-session directory)
            roi_box: starts off as (center of box x as % of screen width,
                                    center of box y as % of screen width,
                                    width of box as percentage of screen width,
                                    height of box as percentage of screen height)
            metrics_writer: Optional MetricsWriter (metrics_writer.py). When
                set, heartbeats, events, and (if it logs frames) per-frame
                motion records are appended to its JSONL file.
            lm_client: Optional VoiceCaddieLM (voicecaddie_lm.py). When set,
                the LM shot queue is the sole clip trigger (video motion
                detection is disabled) and run()/cleanup() manage its
                lifecycle.
        """
        self.camera1_id = camera1_id
        self.camera2_id = camera2_id
        self.output_dir = output_dir
        self.buffer_seconds = buffer_seconds
        self.cooldown_seconds = cooldown_seconds
        # Stored because _adopt_measured_capabilities needs it: post-roll
        # frames are recomputed from the measured fps, not the config target.
        self.post_swing_seconds = post_swing_seconds
        self.motion_threshold = motion_threshold
        self.fps = fps
        self.resolution_camera1 = resolution_camera1
        self.resolution_camera2 = resolution_camera2
        
        # Create output directory if it doesn't exist
        os.makedirs(output_dir, exist_ok=True)
        
        # Initialize cameras
        self.cap1 = None
        self.cap2 = None
        
        # Frame buffers (circular buffer to store frames before swing)
        buffer_size = int(buffer_seconds * fps)
        self.buffer1 = deque(maxlen=buffer_size)
        self.buffer2 = deque(maxlen=buffer_size)
        
        # State tracking
        self.is_recording = False
        self.recording_frames1 = []
        self.recording_frames2 = []
        self.last_swing_time = 0
        
        # Motion detection
        self.current_frame1 = None
        self.current_frame2 = None
        # Swing detection: per-frame motion energy + centroid feed the fusion
        # detector; the events it emits drive the clip-save path in
        # process_frame/_advance_swing_recording.
        self.motion = MotionAnalyzer()
        self.detector = SwingDetector(fps=fps, cooldown_sec=cooldown_seconds)
        self.events = []  # SwingEvents emitted during this run
        self.post_roll_remaining = 0  # countdown of post-swing tail frames
        self.post_motion_frames = int(fps * post_swing_seconds)  # Record after motion stops
        self.roi_box = roi_box  # Region of interest box (x, y, w, h)
        self.downscale_factor = downscale_factor  # Factor to downscale frames for processing
        self.metrics_writer = metrics_writer  # JSONL sink; None disables
        # LM shot-queue state. _pending_lm_* carry the trigger shot's payload
        # to the clip overlay (Task 5); _pending_lm_source defaults to "video"
        # so a clip with no LM event still records a source.
        self.lm_client = lm_client
        self.club_window = None
        self._pending_lm_metrics = None
        self._pending_lm_source = "video"
        # Batch-capture state (Task 2). batch_total=0 keeps the legacy
        # unlimited-monitoring behavior; >=1 arms batch mode. idle_timeout_s
        # and _last_detection_time backstop an idle garage session: run()
        # enforces them; both None disable the backstop.
        self.batch_total = batch_count
        self.swings_saved = 0
        self.saved_paths = []
        self.batch_dir = None
        self.idle_timeout_s = IDLE_TIMEOUT_SECONDS
        self._last_detection_time = None
        self.frame_count = 0
        self.last_epoch_frame_count = 0
        self.epoch_time = None
        # Manual capture-mode state. Separate from the swing-recording state
        # (is_recording / post_roll_remaining) so batch recording and cleanup()
        # are untouched. The two modes are mutually exclusive, so
        # recording_frames1/2 are reused here as this mode's frame accumulator.
        self.capture_dir = None
        self.capture_good = 0
        self.capture_bad = 0
        self.is_capturing = False
        self.capture_label = None
        self.capture_post_remaining = 0
        self._capture_start_frame = None
        self._capture_end_frame = None

        if tk is not None:
            root = tk.Tk()
            self.screen_width = root.winfo_screenwidth()
            root.destroy()
        else:
            # No display to query; output clips fall back to the combined
            # camera width so combine_frames_side_by_side still has a target.
            self.screen_width = (self.resolution_camera1[0]
                                 + self.resolution_camera2[0])
        
    #def set_roi_box(self, x1, y1, x2, y2):
    #    """Update the ROI box coordinates."""
    #    self.roi_box = (x1, y1, x2, y2)

    def initialize_cameras(self):
        """Open both cameras, probe the resolution x fps tradeoff, and adopt
        the measured capabilities.

        Everything fps-derived -- buffers, post-roll, the detector's frame
        gates -- is sized from the rate the hardware actually delivers, not
        the config target. Frame rate takes precedence over resolution. When
        the two rates differ, the slower camera is handed to a background
        thread (Option B) so the loop runs at the faster rate.
        """
        # Each probe opens and returns its own live capture (front view from
        # camera2_id, back view from camera1_id -- config comments are stale).
        # The camera is never reconfigured mid-stream; see _probe_resolution_fps.
        probed1 = _probe_resolution_fps(self.camera2_id, self.resolution_camera1)
        if probed1 is None:
            raise RuntimeError(f"Camera {self.camera2_id} probe found no usable resolution/FPS mode")
        self.cap1, probe1 = probed1
        probed2 = _probe_resolution_fps(self.camera1_id, self.resolution_camera2)
        if probed2 is None:
            raise RuntimeError(f"Camera {self.camera1_id} probe found no usable resolution/FPS mode")
        self.cap2, probe2 = probed2
        self.resolution_camera1 = probe1[0]
        self.resolution_camera2 = probe2[0]
        print(f"Camera {self.camera2_id} (front): "
              f"{probe1[0][0]}x{probe1[0][1]} @ {probe1[1]:.1f} fps measured")
        print(f"Camera {self.camera1_id} (back): "
              f"{probe2[0][0]}x{probe2[0][1]} @ {probe2[1]:.1f} fps measured")
        self._adopt_measured_capabilities([probe1[1], probe2[1]])
        if probe1[1] != probe2[1]:
            # Option B: the SLOWER camera runs on a background thread so the
            # loop runs at the FASTER rate (the writer's fps too). Equal rates
            # → no thread; both cameras are read blocking, as before.
            slow_cap = self.cap2 if probe1[1] > probe2[1] else self.cap1
            self._slow_cap = slow_cap
            self._slow_stop = threading.Event()
            self._slow_ready = threading.Event()
            self._slow_frame = None
            self._slow_lock = threading.Lock()
            self._slow_thread = threading.Thread(
                target=self._slow_camera_loop, args=(slow_cap,), daemon=True)
            self._slow_thread.start()
            print(f"Composite fps: {self.fps:.1f} (faster camera); "
                  f"slower camera threaded @ {min(probe1[1], probe2[1]):.1f} fps")
        else:
            print(f"Adopted fps: {self.fps:.1f} (both cameras same rate)")

        # ROI box percentages -> pixels at the chosen resolutions. These
        # lines are verbatim from the old initialize_cameras() (L169-174);
        # the old do_max block and its duplicate mislabeled "Max resolution"
        # print are gone with this rewrite.
        center_x = int(self.resolution_camera1[0] * self.roi_box[0])
        center_y = int(self.resolution_camera1[1] * self.roi_box[1])
        self.roi_box = (center_x - int((self.resolution_camera1[0] * self.roi_box[2]) / 2),
                        center_y - int((self.resolution_camera1[1] * self.roi_box[3]) / 2),
                        center_x + int((self.resolution_camera1[0] * self.roi_box[2]) / 2),
                        center_y + int((self.resolution_camera1[1] * self.roi_box[3]) / 2))
        print(self.roi_box)

    def _adopt_measured_capabilities(self, measured_rates: list[float]) -> None:
        """Adopt the cameras' actual sustained rates so buffers, post-roll,
        detector gates and the clip writer all agree with the hardware.

        The composite writer runs at the FASTER camera's rate (Option B); the
        slower camera is threaded elsewhere (initialize_cameras) so the loop
        is never rate-limited by it. Zero measurements (camera died mid-probe)
        are ignored; if nothing measured positive, the config target is kept.
        """
        positives = [r for r in measured_rates if r > 0]
        if not positives:
            return
        self.fps = max(positives)
        buffer_size = int(self.buffer_seconds * self.fps)
        # deque.maxlen is read-only; the buffers are empty here (adoption runs
        # before the loop), so recreating them drops nothing.
        self.buffer1 = deque(maxlen=buffer_size)
        self.buffer2 = deque(maxlen=buffer_size)
        self.post_motion_frames = int(self.post_swing_seconds * self.fps)
        # Fresh detector at the adopted rate; no frames processed yet
        # (initialize_cameras runs before the loop), so nothing is lost.
        self.detector = SwingDetector(fps=self.fps, cooldown_sec=self.cooldown_seconds)

    def _slow_camera_loop(self, cap):
        """Background thread body: read `cap` as fast as it delivers and park
        each frame in the slot the run loop reads from.

        Only runs while _slow_stop is unset. read() blocks at the camera's own
        rate, so this thread paces itself and the main loop never waits on it.
        A dead camera breaks the thread; the slot keeps its last good frame, so
        the loop degrades (stale pane) instead of crashing.
        """
        while not self._slow_stop.is_set():
            try:
                ok, frame = cap.read()
            except Exception as e:  # cap released under us; keep the slot
                print(f"Slow camera thread stopped: {e}")
                break
            if not ok:
                break
            with self._slow_lock:
                self._slow_frame = frame.copy()
            self._slow_ready.set()

    def _read_frame(self, cap):
        """Read `cap`, or take the threaded slow camera's latest frame.

        The slow camera is owned by its background thread; the run loop must
        never read that cap directly (two readers on one capture race and drop
        frames). Legacy and __new__-built instances (which never call
        initialize_cameras) have no thread state, so the getattr defaults fall
        back to a blocking read -- that keeps the legacy e2e test working.

        If the thread has not parked a frame yet (startup race), wait up to
        _SLOW_FIRST_FRAME_TIMEOUT for its first frame rather than reporting a
        spurious failure: run()'s priming reads and the first process_frame
        call happen immediately after initialize_cameras starts the thread,
        and run() BREAKS the loop on a failed read -- one spurious (False,
        None) would end the session. After the first park the Event stays set,
        so the wait is never paid again.
        """
        thread = getattr(self, "_slow_thread", None)
        if (thread is not None and thread.is_alive()
                and getattr(self, "_slow_cap", None) is cap):
            if not self._slow_ready.wait(timeout=_SLOW_FIRST_FRAME_TIMEOUT):
                return (False, None)
            with self._slow_lock:
                frame = self._slow_frame
            return (frame is not None, frame.copy() if frame is not None else None)
        return cap.read()
    
    def _compose_clip_frame(self, frame1, frame2, lm_lines):
        """Compose one saved-clip frame: [text panel | camera1 | camera0].

        With overlay lines the metrics render in a dedicated left column (black
        panel, white text) so they never cover the cameras; the two camera
        frames share the width left over after the panel. Without lines this is
        the plain side-by-side pair, so a clip with no launch-monitor metrics
        is unchanged.
        """
        if not lm_lines:
            return self.combine_frames_side_by_side(frame1, frame2)
        # Size the panel to the widest line so no line clips horizontally.
        max_w = max(cv2.getTextSize(t, _LM_PANEL_FONT, _LM_PANEL_SCALE,
                                    _LM_PANEL_THICKNESS)[0][0]
                    for t in lm_lines)
        panel_w = max_w + 2 * _LM_PANEL_PAD
        # Equalise camera heights, concatenate, and resize the pair to the
        # width left over after the panel (mirrors combine_frames_side_by_side).
        h1, w1 = frame1.shape[:2]
        h2, w2 = frame2.shape[:2]
        if h1 != h2:
            th = min(h1, h2)
            frame1 = cv2.resize(frame1, (int(w1 * th / h1), th))
            frame2 = cv2.resize(frame2, (int(w2 * th / h2), th))
        pair = np.hstack((frame1, frame2))
        ph, pw = pair.shape[:2]
        avail_w = self.screen_width - panel_w
        pair = cv2.resize(pair, (avail_w, int(ph * avail_w / pw)))
        # Black panel, white text; line spacing fits the panel height.
        panel = np.zeros((pair.shape[0], panel_w, 3), dtype=np.uint8)
        n = len(lm_lines)
        step = min(_LM_PANEL_MAX_STEP,
                   (pair.shape[0] - 2 * _LM_PANEL_MARGIN) // n)
        first_baseline = _LM_PANEL_MARGIN + step
        for i, text in enumerate(lm_lines):
            cv2.putText(panel, text, (_LM_PANEL_PAD,
                                      first_baseline + i * step),
                        _LM_PANEL_FONT, _LM_PANEL_SCALE,
                        (255, 255, 255), _LM_PANEL_THICKNESS)
        return np.hstack((panel, pair))

    def combine_frames_side_by_side(self, frame1, frame2):
        """
        Combine two frames side by side.
        
        Args:
            frame1: First frame (left)
            frame2: Second frame (right)
            
        Returns:
            Combined frame
        """
        # Ensure frames are the same height
        h1, w1 = frame1.shape[:2]
        h2, w2 = frame2.shape[:2]
        
        if h1 != h2:
            # Resize to match height
            target_height = min(h1, h2)
            frame1 = cv2.resize(frame1, (int(w1 * target_height / h1), target_height))
            frame2 = cv2.resize(frame2, (int(w2 * target_height / h2), target_height))
        
        # Concatenate horizontally
        combined = np.hstack((frame1, frame2))
        h, w = combined.shape[:2]
        scale = self.screen_width / w
        new_size = (self.screen_width, int(h * scale))
        combined = cv2.resize(combined, new_size)
        return combined
    
    def save_swing_video(self, max_duration=4.0):
        """Save the recorded swing as a video file.

        Batch mode (batch_dir set): sequential names swing_01.mp4, ... in
        the session directory; the counter advances ONLY here, after the
        file is fully written, so an event whose clip never saved (early
        stop) is never counted. Non-batch: timestamped names in output_dir
        (unchanged legacy behavior).

        When this clip was triggered by the launch monitor, the decoded shot
        metrics render in a dedicated left text column on every frame (so they
        never cover the video). They are consumed (cleared) here so a later
        video-mode clip is never annotated with stale numbers.

        Args:
            max_duration: Keep at most this many seconds of the recording,
                regardless of total clip length (absolute trimming). Defaults
                to 4.0 so a saved swing is ~4 s no matter how long the buffer
                ran; pass None to disable trimming entirely.
        """
        # Consume the LM shot metrics for THIS clip up front: clearing before
        # the "no frames" short-circuit guarantees a later clip is never
        # overlaid even if this save produced nothing.
        lm_metrics = self._pending_lm_metrics
        self._pending_lm_metrics = None
        
        if not self.recording_frames1 or not self.recording_frames2:
            print("No frames to save")
            return
        if self.batch_dir is not None:
            n = self.swings_saved + 1
            output_path = os.path.join(self.batch_dir, f"swing_{n:02d}.mp4")
        else:
            timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            output_path = os.path.join(self.output_dir, f"swing_{timestamp}.mp4")
        print(f"Saving swing video to: {output_path}")

        # The launch-monitor metrics render in their own left text column (not
        # over the video); lm_overlay_lines is computed once for the whole clip.
        lm_lines = lm_overlay_lines(lm_metrics) if lm_metrics else []

        # Writer size comes from the composed clip frame (the code below writes
        # exactly these), not a single camera frame.
        sample_frame = self._compose_clip_frame(
            self.recording_frames1[0],
            self.recording_frames2[0],
            lm_lines,
        )
        height, width = sample_frame.shape[:2]

        fourcc = cv2.VideoWriter_fourcc(*'mp4v')
        out = cv2.VideoWriter(output_path, fourcc, self.fps, (width, height))

        fzip = list(zip(self.recording_frames1, self.recording_frames2))
        
        # Absolute trimming: keep only frames up to max_duration seconds worth.
        max_frames = int(max_duration * self.fps) if max_duration else len(fzip)
        fzip_kept = fzip[:max_frames]
        
        for frame1, frame2 in fzip_kept:
            out.write(self._compose_clip_frame(frame1, frame2, lm_lines))

        out.release()

        duration = len(fzip_kept) / self.fps
        print(f"Saved swing video: {output_path} ({duration:.2f} seconds, "
              f"{len(fzip_kept)} frames)")
        if self.batch_dir is not None:
            # Counter commits after the write, not before: a failed or
            # truncated write must not claim a captured swing.
            self.swings_saved = n
            self.saved_paths.append(output_path)
            print(f"Swing {n}/{self.batch_total} saved")

    def _make_batch_dir(self):
        """Create and return output/batch_YYYYMMDD_HHMMSS/ for this session.

        Uniquified on collision: two sessions started in the same second
        (crash, then immediate retry) would otherwise share one directory
        and overwrite each other's swing_NN.mp4.
        """
        base = os.path.join(self.output_dir,
                            f"batch_{datetime.now().strftime('%Y%m%d_%H%M%S')}")
        path, suffix = base, 2
        while os.path.exists(path):
            path = f"{base}_{suffix}"
            suffix += 1
        os.makedirs(path)
        return path

    def _finish_session(self):
        """Batch-mode end-of-session summary: console + paths.txt in the
        session directory. Called from run()'s finally, AFTER cleanup(), so
        a clip saved mid-stop is already counted in self.saved_paths."""
        if self.batch_dir is None:
            return
        captured = len(self.saved_paths)
        print(f"\nBatch session complete: {captured}/{self.batch_total} clips captured")
        print(f"Session directory: {self.batch_dir}")
        for p in self.saved_paths:
            print(f"  {p}")
        paths_file = os.path.join(self.batch_dir, "paths.txt")
        with open(paths_file, "w") as f:
            for p in self.saved_paths:
                f.write(p + "\n")
        print(f"Wrote {paths_file}")
        
    def process_frame(self, detect=True):
        """Process a single frame from both cameras.

        detect=False ingests the frame (read/buffer/metrics) but skips the
        swing-detection seam -- used by run_capture, where labeling is a
        manual keypress, not an automatic event. Motion analysis and the
        per-frame metrics write run unconditionally either way.
        """
        # Read frames. The threaded slow camera is served from the background
        # thread's slot (_read_frame); the fast camera (or both, when no
        # thread runs) is read blocking, which paces the loop.
        ret1, frame1 = self._read_frame(self.cap1)
        ret2, frame2 = self._read_frame(self.cap2)

        if not ret1 or not ret2:
            print("Failed to read from cameras")
            return False

        # Store current frames for display
        self.current_frame1 = frame1
        self.current_frame2 = frame2

        # Always add frames to circular buffer
        self.buffer1.append(frame1.copy())
        self.buffer2.append(frame2.copy())

        # Swing detection seam: analyze the front camera for motion energy +
        # centroid and feed the fusion detector. The old detect_ball-every-5th-
        # frame ROI + HoughCircles path is gone: the detector's rolling
        # baseline normalizes illumination, its temporal-structure gates reject
        # walking, and ball evidence is an optional confidence boost only --
        # never a precondition, since the reference clip has no clean ball.
        gray1 = cv2.cvtColor(frame1, cv2.COLOR_BGR2GRAY)
        fm = self.motion.analyze(gray1)
        if self.metrics_writer is not None:
            # Per-frame motion record; the writer computes `spread` from its
            # own previous centroid (see metrics_writer.py).
            self.metrics_writer.write_frame(self.frame_count, fm.energy,
                                             fm.centroid)
        if detect:
            if self.lm_client is not None:
                # LM mode: the launch monitor is the sole trigger. Per-frame
                # motion metrics still logged above; the video detector is
                # untouched. A shot that starts a clip must not also advance
                # it on the same frame (begin XOR advance), so the frame that
                # triggered recording isn't double-appended as post-roll 1.
                started = self._drain_lm_shots()
                if self.is_recording and not started:
                    self._advance_swing_recording()
            else:
                event = self._process_motion(fm.energy, fm.centroid,
                                             shape=fm.shape)
                if event is not None:
                    self._begin_swing_recording(event)
                elif self.is_recording:
                    self._advance_swing_recording()

        return True

    def _process_motion(self, energy, centroid=None, ball_present=False,
                        shape=None):
        """Feed one frame's motion summary into the swing detector.

        Single detection seam: production (process_frame) passes the real
        MotionAnalyzer output; headless tests pass energy only. Returns the
        SwingEvent closed by this frame, or None. When no centroid is given,
        the last known one is reused: the compactness gate needs centroid
        data, and a burst whose frames all lack it would otherwise be
        rejected for want of evidence. `shape` (h, w) is forwarded so the
        detector's compactness cap scales to the capture resolution; None
        means "unknown shape" and keeps the absolute-pixel fallback.
        """
        if centroid is None:
            centroid = self._last_centroid
        else:
            self._last_centroid = centroid
        event = self.detector.update(
            FrameMotion(energy=energy, centroid=centroid, shape=shape),
            ball_present=ball_present)
        if event is not None:
            self._record_swing_event(event, source="video")
        return event

    def _record_swing_event(self, event, source, lm_metrics=None):
        """Append a closed swing and log it to the metrics writer.

        Shared record path for both triggers: _process_motion (video, source
        "video") and _drain_lm_shots (launch monitor, source "lm" with the
        additive lm_metrics payload). Resets the idle backstop clock on every
        event -- NOT on saved clips -- so a user who keeps swinging is never
        timed out even while clips are dropping.
        """
        self.events.append(event)
        self._last_detection_time = time.monotonic()
        if self.metrics_writer is not None:
            self.metrics_writer.write_event(event, emit_index=len(self.events) - 1,
                                             source=source, lm_metrics=lm_metrics)

    def _drain_lm_shots(self):
        """Drain the LM shot queue; return True if a shot started a clip.

        Stale shots (older than buffer_seconds) are discarded: the ring buffer
        no longer covers them. Only ball-hit shots trigger recording (user
        decision #2); a non-hit notification is logged and skipped. The first
        accepted shot snapshots the buffer via _begin_swing_recording, so the
        caller must not also advance the same frame (begin XOR advance).
        Only the shot that STARTS a clip owns the overlay payload: a second
        shot arriving during post-roll is logged but must not overwrite the
        in-progress clip's metrics (it gets no clip of its own).
        """
        started = False
        while True:
            try:
                shot = self.lm_client.shot_queue.get_nowait()
            except queue.Empty:
                break
            age = time.monotonic() - shot.arrival
            if age > self.buffer_seconds:
                print(f"LM shot stale ({age:.1f}s old); discarding")
                continue
            if not shot.ball_hit:
                # Not a swing: the LM reported a non-ball-hit notification.
                print("[lm] skipping non-ball-hit shot")
                continue
            event = SwingEvent(start_frame=0, end_frame=self.frame_count,
                               peak_frame=self.frame_count,
                               confidence=shot.confidence)
            self._record_swing_event(event, source="lm", lm_metrics=shot.metrics)
            if not self.is_recording:
                # Set the overlay payload only when this shot actually starts a
                # clip; otherwise a second shot in the post-roll window would
                # overwrite the in-progress clip's metrics (review #1).
                self._pending_lm_metrics = shot.metrics
                self._pending_lm_source = "lm"
                self._begin_swing_recording(event)
                started = True
        return started

    def _begin_swing_recording(self, event):
        """Snapshot the ring buffer as pre-roll and start post-roll capture.

        The buffer already holds `buffer_seconds` of video up to and
        including the burst, so it covers the design's pre-roll; the
        post-swing tail is captured frame by frame in
        _advance_swing_recording and written by save_swing_video.
        """
        if self.is_recording:
            # The detector's cooldown normally prevents this (it exceeds the
            # post-roll length by default); the guard keeps a shortened
            # cooldown from interleaving two clips.
            return
        self.recording_frames1 = list(self.buffer1)
        self.recording_frames2 = list(self.buffer2)
        self.is_recording = True
        self.post_roll_remaining = self.post_motion_frames
        print(f"Swing detected (peak frame {event.peak_frame}, confidence "
              f"{event.confidence:.2f}); recording post-roll")

    def _advance_swing_recording(self):
        """Append one post-roll frame; write the clip when the tail ends."""
        # Copy so the clip owns its frames: the live display path draws
        # rectangles onto current_frame1/2 in place.
        self.recording_frames1.append(self.current_frame1.copy())
        self.recording_frames2.append(self.current_frame2.copy())
        self.post_roll_remaining -= 1
        if self.post_roll_remaining <= 0:
            self.save_swing_video()
            self.is_recording = False
    
    def _batch_stop_reason(self):
        """Why should the batch loop stop? None to keep going.

        "complete": all batch_total clips saved. "idle": no detection event
        for idle_timeout_s (the garage backstop; resets on every event in
        _process_motion, not on saved clips).
        """
        if self.swings_saved >= self.batch_total:
            return "complete"
        idle_s = time.monotonic() - self._last_detection_time
        if idle_s > self.idle_timeout_s:
            return "idle"
        return None

    def _show_final_frame(self):
        """Show the final count in the window for 2 s before cleanup closes it."""
        if self.current_frame1 is None or self.current_frame2 is None:
            return
        frame = self.combine_frames_side_by_side(self.current_frame1.copy(),
                                                 self.current_frame2.copy())
        text = f"SWINGS {self.swings_saved}/{self.batch_total} COMPLETE"
        cv2.putText(frame, text, (10, 30), cv2.FONT_HERSHEY_SIMPLEX, 1,
                    (0, 255, 255), 2)
        cv2.imshow("Golf Swing Analyzer", frame)
        cv2.waitKey(2000)

    def _capture_key_action(self, key: int) -> str | None:
        """Map a waitKey() scan code to a capture action.

        Pure lookup — no buffer, cv2, or instance-state access — so it is
        trivially unit-testable in isolation. Returns 'good'/'bad' for label
        presses, 'quit' to end the capture session, and None for any other
        key (including -1, which waitKey() returns when no key was pressed).
        """
        return {ord('s'): 'good', ord('n'): 'bad', ord('q'): 'quit'}.get(key)

    def _make_capture_dir(self):
        """Create and return output/capture_YYYYMMDD_HHMMSS/ for this session.

        Mirrors _make_batch_dir: uniquified on collision so two capture sessions
        started within the same second don't share a directory.
        """
        base = os.path.join(self.output_dir,
                            f"capture_{datetime.now().strftime('%Y%m%d_%H%M%S')}")
        path, suffix = base, 2
        while os.path.exists(path):
            path = f"{base}_{suffix}"
            suffix += 1
        os.makedirs(path)
        return path

    def _capture_begin(self, label: str):
        """Start a capture: snapshot the pre-roll and arm the post-roll.

        Mirrors _begin_swing_recording. buffer1/2 hold independent copies (see
        process_frame), so their last CAPTURE_PRE_ROLL_SECONDS frames are the
        pre-roll and _save_capture_clip can draw on them without touching the
        live buffers. The post-roll is appended frame by frame in
        _capture_advance. A re-entrant call is ignored so a double-tap during
        the post-roll can't start a second clip or overwrite the in-flight one.
        """
        if self.is_capturing:
            return
        pre = int(CAPTURE_PRE_ROLL_SECONDS * self.fps)
        self.recording_frames1 = list(self.buffer1)[-pre:]
        self.recording_frames2 = list(self.buffer2)[-pre:]
        self.is_capturing = True
        self.capture_label = label
        self.capture_post_remaining = int(CAPTURE_POST_ROLL_SECONDS * self.fps)
        # Global index of the clip's first frame, so labels.jsonl joins the
        # features.jsonl sidecar (Task 3) by frame range. max(0, ·) clamps a
        # buffer that hasn't filled the pre-roll window yet (early in a session).
        self._capture_start_frame = max(0, self.frame_count - pre)
        # Record the press time now: the post-roll ends ~CAPTURE_POST_ROLL_SECONDS
        # later, so reading time.time() at save would report the wrong instant.
        self._capture_press_time = time.time()

    def _capture_advance(self):
        """Append one post-roll frame; write the clip when the tail ends.

        Mirrors _advance_swing_recording. current_frame1/2 are copied because
        the display path draws the ROI rectangle onto them in place; sharing them
        would corrupt the saved clip as the loop keeps running.
        """
        self.recording_frames1.append(self.current_frame1.copy())
        self.recording_frames2.append(self.current_frame2.copy())
        self.capture_post_remaining -= 1
        if self.capture_post_remaining <= 0:
            self._save_capture_clip()
            self.is_capturing = False

    def _save_capture_clip(self):
        """Write the captured clip and append its label to labels.jsonl.

        Mirrors save_swing_video's VideoWriter block, but names clips
        good_NN.mp4/bad_NN.mp4 from per-label counters and appends one JSON line
        to labels.jsonl so the clip joins the feature sidecar by frame range.
        recording_frames1/2 are intentionally NOT reset: save_swing_video doesn't
        reset either -- the accumulator is overwritten by _capture_begin on the
        next capture, and is_capturing=False gates _capture_advance so stale
        frames can't leak into a later clip.
        """
        if not self.recording_frames1 or not self.recording_frames2:
            print("No frames to save")
            return
        # Per-label counters: good and bad number independently.
        if self.capture_label == "good":
            n = self.capture_good + 1
        else:
            n = self.capture_bad + 1
        filename = f"{self.capture_label}_{n:02d}.mp4"
        output_path = os.path.join(self.capture_dir, filename)
        print(f"Saving capture clip to: {output_path}")

        # VideoWriter needs the combined output dimensions up front; the sample
        # frame (first pre-roll frame) gives them, exactly as save_swing_video.
        sample_frame = self.combine_frames_side_by_side(
            self.recording_frames1[0], self.recording_frames2[0])
        height, width = sample_frame.shape[:2]

        fourcc = cv2.VideoWriter_fourcc(*'mp4v')
        out = cv2.VideoWriter(output_path, fourcc, self.fps, (width, height))

        for frame1, frame2 in zip(self.recording_frames1, self.recording_frames2):
            out.write(self.combine_frames_side_by_side(frame1, frame2))

        out.release()

        frames = len(self.recording_frames1)
        # _capture_begin sets _capture_start_frame before any clip is saved, so
        # in production this is never None; the fallback keeps the unit test
        # (which calls _save_capture_clip directly) from crashing. A stream that
        # ends mid post-roll still reports its true length here.
        start_frame = (self._capture_start_frame
                       if self._capture_start_frame is not None else 0)
        end_frame = start_frame + frames - 1
        self._capture_end_frame = end_frame
        record = {
            "file": filename,
            "label": self.capture_label,
            # Press time from _capture_begin; the fallback covers the unit test
            # that calls _save_capture_clip directly without going through it.
            "t_press": getattr(self, "_capture_press_time", time.time()),
            "pre_roll_s": CAPTURE_PRE_ROLL_SECONDS,
            "post_roll_s": CAPTURE_POST_ROLL_SECONDS,
            "frames": frames,
            "fps": self.fps,
            "start_frame": start_frame,
            "end_frame": end_frame,
        }
        with open(os.path.join(self.capture_dir, "labels.jsonl"), "a") as f:
            f.write(json.dumps(record) + "\n")

        # Counters commit after the write succeeds, not before: a failed or
        # truncated write must not claim a captured clip.
        if self.capture_label == "good":
            self.capture_good = n
        else:
            self.capture_bad = n

        print(f"Saved capture clip: {output_path} ({frames} frames)")

    def run_capture(self, duration=None):
        """Manual capture session: label each clip with a keypress.

        Unlike run(), this loop does NOT run the swing detector. Every frame
        is ingested via process_frame(detect=False) (read/buffer/metrics only)
        and clips start and stop on an explicit 's'/'n'/'q' press mapped by
        _capture_key_action. Display is forced on -- the status overlay and key
        hints ARE the UX, and run_analyzer.py already rejects --capture with
        --no-display.

        A clip spans CAPTURE_PRE_ROLL_SECONDS before the press (snapshotted from
        the ring buffer by _capture_begin) and CAPTURE_POST_ROLL_SECONDS after
        it (appended by _capture_advance). The iteration that begins a capture
        does NOT advance, so the buffer snapshot -- which already includes the
        current frame -- is not duplicated into the post-roll.

        Args:
            duration: Optional wall-clock cap in seconds. When reached the loop
                stops on its own; a clip still in its post-roll is saved from
                the finally block rather than dropped.
        """
        self.epoch_time = time.time()
        deadline = None if duration is None else self.epoch_time + duration
        # Capture mode forces a display: run_analyzer.py already rejects
        # --capture with --no-display, so this is belt-and-suspenders for
        # direct API callers (mirrors the batch branch in run()).
        self.capture_dir = self._make_capture_dir()
        print(f"Capture mode: labeling swings -> {self.capture_dir}")
        # Per-frame motion sidecar; frames=True so features.jsonl joins each
        # clip's frame range via labels.jsonl start_frame/end_frame.
        self.metrics_writer = MetricsWriter(
            os.path.join(self.capture_dir, "features.jsonl"), frames=True)

        try:
            self.initialize_cameras()
            print("Capture started. Press 's'=good, 'n'=non-swing, 'q'=quit.")
            print(f"Monitoring cameras {self.camera1_id} and {self.camera2_id}...")

            while True:
                # Ingest the frame WITHOUT running detection (detect=False);
                # a failed read ends the session (finite streams self-terminate).
                if not self.process_frame(detect=False):
                    break

                self.frame_count += 1
                current_time = time.time()
                if deadline is not None and current_time >= deadline:
                    print(f"Duration limit ({duration:g}s) reached; stopping.")
                    break

                if (self.current_frame1 is not None
                        and self.current_frame2 is not None):
                    display_frame = self.combine_frames_side_by_side(
                        self.current_frame1, self.current_frame2)
                    status = (f"GOOD {self.capture_good}   BAD {self.capture_bad}"
                              f"   s=swing n=non-swing q=quit")
                    color = (0, 0, 255) if self.is_capturing else (0, 255, 0)
                    cv2.putText(display_frame, status, (10, 30),
                                cv2.FONT_HERSHEY_SIMPLEX, 0.7, color, 2)
                    cv2.imshow("Golf Swing Analyzer", display_frame)

                key = cv2.waitKey(1) & 0xFF
                action = self._capture_key_action(key)
                if action == "quit":
                    print("Quitting capture session...")
                    break
                if action in ("good", "bad"):
                    # _capture_begin snapshots the pre-roll INCLUDING this
                    # frame, so this iteration must NOT advance -- the post-roll
                    # starts on the next frame.
                    self._capture_begin(action)
                elif self.is_capturing:
                    self._capture_advance()

        finally:
            # A stream that ends (or 'q'/duration) mid post-roll still gets its
            # partial clip saved rather than dropped. cleanup() only saves
            # partial SWINGS (is_recording); capture clips live behind
            # is_capturing, so that save happens here.
            if self.is_capturing:
                self._save_capture_clip()
            self.metrics_writer.close()
            self.cleanup()
            print(f"Capture session summary: {self.capture_good} good, "
                  f"{self.capture_bad} bad -> {self.capture_dir}")
            print(f"Labels: {os.path.join(self.capture_dir, 'labels.jsonl')}")

    def run(self, display=True, duration=None):
        """
        Run the golf swing analyzer.
        
        Args:
            display: If True, display live camera feeds
            duration: Optional wall-clock cap in seconds. When reached the
                loop stops on its own (headless runs over SSH must
                self-terminate); cleanup() still saves any swing in progress.
        """
        self.epoch_time = time.time()
        # Deadline anchor is kept separate from epoch_time: the 5 s FPS print
        # below resets epoch_time every 5 s, which would corrupt a deadline
        # derived from it.
        deadline = None if duration is None else self.epoch_time + duration
        # Heartbeat cadence (1 s) has its own clock and frame baseline so it
        # never interferes with the 5 s FPS print.
        next_heartbeat = self.epoch_time + 1.0
        hb_base_frame = self.frame_count
        hb_base_time = self.epoch_time
        if self.batch_total > 0:
            # Spec: batch status is on-screen; run_analyzer.py already
            # rejects --batch with --no-display, so forcing display here is
            # belt-and-suspenders for direct API callers.
            display = True
            self.batch_dir = self._make_batch_dir()
            self._last_detection_time = time.monotonic()
            print(f"Batch mode: capturing {self.batch_total} swings -> {self.batch_dir}")

        try:
            self.initialize_cameras()
            print("Golf Swing Analyzer started. Press 'q' to quit.")
            print(f"Monitoring cameras {self.camera1_id} and {self.camera2_id}...")
            print(f"Output directory: {self.output_dir}")

            # Priming reads for the frame-size prints below. Under Option B
            # one cap is owned by its background thread; _read_frame waits
            # for that thread's first frame instead of racing it on the cap.
            ret1, frame1 = self._read_frame(self.cap1)
            ret2, frame2 = self._read_frame(self.cap2)
            if ret1:
                print(f"Camera 1 frame size: {frame1.shape}")  # (height, width, channels)
            if ret2:
                print(f"Camera 2 frame size: {frame2.shape}")

            # LM mode: start the BLE client on its own thread so it scans and
            # connects while the frame loop runs; shots arrive via
            # _drain_lm_shots in process_frame.
            if self.lm_client is not None:
                self.lm_client.start()
                # Club picker is a separate tkinter window (highgui has no
                # menu bar); only when a display is actually available.
                # Create quit event BEFORE constructing club window so the
                # Quit button can signal clean shutdown via on_quit callback.
                self._quit_requested = threading.Event()
                if display and tk is not None:
                    self.club_window = ClubWindow(
                        self.lm_client, on_quit=self._quit_requested.set)

            while True:
                success = self.process_frame()
                if not success:
                    break

                self.frame_count += 1
                current_time = time.time()

                # Quit button callback fires this event; break through finally
                # so cleanup() runs normally (no Ctrl-C / Tcl teardown issues).
                if getattr(self, '_quit_requested', None) is not None \
                        and self._quit_requested.is_set():
                    print("Quit requested via Club window")
                    break

                # One deadline check per iteration covers both the display
                # and headless branches (the loop body is shared).
                if deadline is not None and current_time >= deadline:
                    print(f"Duration limit ({duration:g}s) reached; stopping.")
                    break

                # Batch end conditions (checked after the deadline so an
                # explicit duration still ends the session on its own terms).
                if self.batch_total > 0:
                    reason = self._batch_stop_reason()
                    if reason is not None:
                        print(f"Batch session {reason}; stopping.")
                        break

                # Heartbeat: liveness + fps measured over the last 1 s window.
                if (self.metrics_writer is not None
                        and current_time >= next_heartbeat):
                    window = max(current_time - hb_base_time, 1e-9)
                    fps = (self.frame_count - hb_base_frame) / window
                    self.metrics_writer.write_heartbeat(
                        current_time, fps, self.frame_count, self.is_recording)
                    next_heartbeat = current_time + 1.0
                    hb_base_frame = self.frame_count
                    hb_base_time = current_time

                if current_time - self.epoch_time > 5:
                    frame_count_diff = self.frame_count - self.last_epoch_frame_count
                    fps = frame_count_diff / (current_time - self.epoch_time)
                    print(f"Processing FPS: {fps:.2f}")

                    self.epoch_time = current_time
                    self.last_epoch_frame_count = self.frame_count
                
                # Display live feed if requested
                if display:
                    # The club window runs its own tkinter event loop on a
                    # dedicated thread (see club_window.py), so the menu needs
                    # no per-frame pump here — it stays responsive on its own.
                    if self.current_frame1 is not None and self.current_frame2 is not None:
                        # Create display frame from stored frames
                        display_frame = self.combine_frames_side_by_side(
                            self.current_frame1, self.current_frame2)
                        
                        # Add status text
                        if self.batch_total > 0:
                            mode = "RECORDING" if self.is_recording else "MONITORING"
                            status = f"SWINGS {self.swings_saved}/{self.batch_total}  {mode}"
                        else:
                            status = "RECORDING" if self.is_recording else "MONITORING"
                        if self.lm_client is not None:
                            status += f" — {club_label(self.lm_client.club)}"
                        color = (0, 0, 255) if self.is_recording else (0, 255, 0)
                        cv2.putText(display_frame, status, (10, 30), 
                                  cv2.FONT_HERSHEY_SIMPLEX, 1, color, 2)
                        
                        cv2.imshow("Golf Swing Analyzer", display_frame)
                    
                    # Check for quit key
                    if cv2.waitKey(1) & 0xFF == ord('q'):
                        print("Quitting...")
                        break
                else:
                    # Small delay when not displaying
                    time.sleep(1.0 / self.fps)

            if self.batch_total > 0 and display:
                self._show_final_frame()

        finally:
            self.cleanup()
            # Summary AFTER cleanup so a clip saved mid-stop (q / Ctrl-C /
            # idle) is already counted in saved_paths.
            if self.batch_total > 0:
                self._finish_session()
    
    def cleanup(self):
        """Release resources."""
        # Stop the slower camera's thread BEFORE releasing any cap: a thread
        # blocked in cap.read() after release crashes the process. The thread
        # checks _slow_stop between reads, so the join takes at most one frame
        # period. The getattr default keeps __new__-built instances (no
        # thread) safe.
        thread = getattr(self, "_slow_thread", None)
        if thread is not None:
            self._slow_stop.set()
            thread.join(timeout=2.0)
            if thread.is_alive():
                print("Warning: slow camera thread did not stop before cap release")
        # Stop the launch-monitor client so its BLE thread doesn't outlive the
        # session. (It never touches the caps, but a clean shutdown stops it.)
        if self.lm_client is not None:
            self.lm_client.stop()
        # Close the club-selection window (run() creates it; None when headless).
        club_win = getattr(self, "club_window", None)
        if club_win is not None:
            club_win.close()
            self.club_window = None
        # Stream ended mid post-roll (e.g. Ctrl-C): save the partial clip
        # instead of dropping the detected swing. run() calls cleanup() in
        # its finally block, so this also covers crashes.
        if self.is_recording:
            self.save_swing_video()
            self.is_recording = False
        if self.cap1 is not None:
            self.cap1.release()
        if self.cap2 is not None:
            self.cap2.release()
        cv2.destroyAllWindows()
        print("Cameras released and windows closed.")


def main():
    """Main entry point for the application."""
    # Configuration
    analyzer = GolfSwingAnalyzer(
        camera1_id=0,                       # Front camera
        camera2_id=1,                       # Back camera
        output_dir="output",                # Output directory for videos
        buffer_seconds=3,                   # Keep 3 seconds of video before swing
        cooldown_seconds=5,                 # Wait 5 seconds between swing detections
        motion_threshold=500,               # Motion detection sensitivity
        fps=30,                             # Frames per second
        resolution_camera1=(640, 480),      # Camera 1 resolution
        resolution_camera2=(640, 480),      # Camera 2 resolution
        post_swing_seconds=2                # Record 2 seconds after motion stops
    )
    
    try:
        analyzer.run(display=True)
    except KeyboardInterrupt:
        print("\nInterrupted by user")
    except Exception as e:
        print(f"Error: {e}")
        import traceback
        traceback.print_exc()


if __name__ == "__main__":
    main()
