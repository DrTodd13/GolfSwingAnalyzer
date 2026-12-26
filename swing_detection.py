"""Swing detection — pure detection logic (no camera I/O, no display).

This module is the detection core consumed by golf_swing_analyzer.py:

- MotionAnalyzer: per-frame motion energy + dominant-blob centroid from a
  grayscale frame (Task 1).
- SwingDetector: rolling baselines, walk-vs-swing discrimination and fusion
  scoring, emitting SwingEvents (Task 2).

Design reference: docs/superpowers/specs/2026-12-10-swing-detection-design.md.
"""

from collections import deque
from dataclasses import dataclass
import math

import cv2
import numpy as np


@dataclass(frozen=True)
class FrameMotion:
    """Per-frame motion summary produced by MotionAnalyzer.

    energy:
        Mean |absdiff| on the downscaled frame (design-doc metric
        E = mean|diff_small|). INTER_AREA preserves the image mean, so this
        equals the mean absdiff at full resolution but costs ~0.05 ms.
        ~0 for a static scene; grows with overall motion magnitude.
    centroid:
        (x, y) in full-resolution pixel coordinates of the largest connected
        motion blob, or None when no blob survives thresholding + morph
        opening. Used downstream for walk-vs-swing compactness/drift checks.
    shape:
        (height, width) of the source frame, or None when the producer has
        no shape to report (synthetic feeds). The detector scales its
        compactness cap by the frame diagonal so one physical radius applies
        at any capture resolution; without shape it falls back to the
        absolute pixel constant.
    """

    energy: float
    centroid: tuple[int, int] | None
    shape: tuple[int, int] | None = None


class MotionAnalyzer:
    """Extracts per-frame motion energy and dominant-blob centroid.

    Pipeline per analyze() call (matches the design doc's measured budget):
      1. INTER_AREA downscale to ``small_size`` (cv2 dsize: width, height;
         for a 720x1280 portrait frame -> 160x90 thumbnail, 8x per axis).
      2. energy = mean |small - prev_small| (scalar).
      3. centroid from the full-resolution chain: |frame - prev_frame| ->
         threshold(diff_threshold) -> 3x3 morph open -> connectedComponents
         -> centroid of the largest component (None if mask is empty).
         Full resolution is used here deliberately: the 8x downscale would
         quantize centroid positions to +-4 px and soften thin moving edges
         below the threshold.
      4. Store the current frame as prev for the next call.

    The first call only primes the previous-frame buffers and reports zero
    energy / no centroid — a diff against "nothing" is meaningless.
    """

    def __init__(self, small_size=(90, 160), diff_threshold=25):
        # small_size is cv2's dsize (width, height). Kept as a plain tuple so
        # resize() can use it directly; the thumbnail buffer shape is derived
        # from it on first use.
        self._small_size = (int(small_size[0]), int(small_size[1]))
        self._diff_threshold = int(diff_threshold)
        # 3x3 cross/disk opening kernel: removes single-pixel sensor noise
        # specks while preserving coherent motion blobs.
        self._open_kernel = cv2.getStructuringElement(cv2.MORPH_OPEN, (3, 3))
        # Previous-frame buffers; allocated lazily on the first analyze().
        self._prev_full: np.ndarray | None = None
        self._prev_small: np.ndarray | None = None
        # Scratch buffers reused every frame to keep the hot path
        # allocation-light (correctness first, but these are trivial).
        self._small_buf: np.ndarray | None = None
        self._diff_full: np.ndarray | None = None
        self._mask: np.ndarray | None = None

    def analyze(self, frame_gray: np.ndarray) -> FrameMotion:
        """Consume one grayscale frame (uint8, HxW) and return FrameMotion.

        Frames must all share the same shape (a single video stream does).
        The input is never mutated; prev buffers are copied/rolled internally.
        """
        small = self._downscale(frame_gray)

        if self._prev_full is None:
            # Prime: no previous frame exists, so motion is undefined.
            self._prev_full = frame_gray.copy()
            self._prev_small = small.copy()
            self._diff_full = np.empty_like(frame_gray)
            self._mask = np.empty(frame_gray.shape, np.uint8)
            return FrameMotion(energy=0.0, centroid=None,
                               shape=frame_gray.shape)

        # --- energy: mean |diff| on the thumbnail -------------------------
        diff_small = cv2.absdiff(small, self._prev_small)
        energy = float(diff_small.mean())

        # --- centroid: largest blob on the full-res thresholded diff -------
        cv2.absdiff(frame_gray, self._prev_full, dst=self._diff_full)
        cv2.threshold(self._diff_full, self._diff_threshold, 255,
                      cv2.THRESH_BINARY, dst=self._mask)
        cv2.morphologyEx(self._mask, cv2.MORPH_OPEN, self._open_kernel,
                         dst=self._mask)
        _, _, stats, centroids = cv2.connectedComponentsWithStats(
            self._mask, connectivity=8)
        centroid = None
        if stats.shape[0] > 1:
            # Label 0 is the background; pick the largest foreground blob.
            areas = stats[1:, cv2.CC_STAT_AREA]
            largest = int(areas.argmax()) + 1
            cx, cy = centroids[largest]
            centroid = (int(round(float(cx))), int(round(float(cy))))

        # --- roll buffers ---------------------------------------------------
        self._prev_full[...] = frame_gray
        self._prev_small[...] = small
        return FrameMotion(energy=energy, centroid=centroid,
                           shape=frame_gray.shape)

    def _downscale(self, frame_gray: np.ndarray) -> np.ndarray:
        """INTER_AREA resize into a reused buffer.

        INTER_AREA averages source blocks, which (a) preserves the image mean
        (so thumbnail energy == full-res energy) and (b) suppresses aliasing
        from fast small motions. Returns the shared scratch buffer — callers
        must not hold it across calls.
        """
        h, w = self._small_size[1], self._small_size[0]
        if self._small_buf is None or self._small_buf.shape != (h, w):
            self._small_buf = np.empty((h, w), np.uint8)
        cv2.resize(frame_gray, self._small_size, dst=self._small_buf,
                   interpolation=cv2.INTER_AREA)
        return self._small_buf


@dataclass(frozen=True)
class SwingEvent:
    """A completed swing as detected by SwingDetector.

    All fields are 0-based frame indices into the consumed frame stream:
    start_frame
        First frame whose smoothed energy crossed the start threshold
        (smoothed > k1 * baseline) after a qualifying quiet gap.
    end_frame
        Frame at which the burst was accepted as finished: after
        quiet_min_sec of consecutive sub-k2*baseline energy (single-frame
        sensor-flicker dips mid-swing are tolerated; see update()).
    peak_frame
        Frame of maximum smoothed energy within the burst.
    confidence
        0..1 fusion score (peak ratio + validation gates + ball evidence).
    """

    start_frame: int
    end_frame: int
    peak_frame: int
    confidence: float


class SwingDetector:
    """Rolling-baseline swing detector with walk rejection (fusion stage).

    Consumes one FrameMotion per frame via update() and emits a SwingEvent
    when a short, compact, quiet-gap-validated motion burst qualifies as a
    swing. Discrimination against walking/jogging is temporal, not
    amplitude-only:

    - amplitude ratio: a burst only starts once smoothed energy exceeds
      k1 * baseline (2x), so sustained walking-level motion never triggers;
    - duration cap: a burst running longer than burst_max_sec is aborted
      without an event (jogging, continuous practice swings);
    - compactness: burst centroids must cluster around their mean within a
      cap scaled to the frame diagonal (a swing pivots in place; a walk
      translates across the frame);
    - quiet gap: a burst may only start after quiet_min_sec of sub-k2
      baseline energy, rejecting bursts glued to prior activity; the same
      gap (not a single sub-k2 frame) ends a burst, so sensor flicker
      dips cannot fragment a swing.

    Ball evidence (ball_present) adds +0.2 to confidence but is never
    required for detection — its absence must not block a clean swing.

    Baseline and smoothing both include the current frame:
    - baseline = median of the last baseline_window_sec*fps frame energies
      (robust to a <=30-frame burst sitting inside the window);
    - smoothed = mean of the last smooth_window energies (kills single-frame
      noise, e.g. a dropped camera bump).
    """

    # Compactness cap: burst centroids must cluster within this radius
    # (px from the burst centroid mean) to count as "pivoting in place"
    # (a swing) rather than translating (walking). Expressed as a fraction
    # of the frame diagonal so the radius scales with capture resolution
    # instead of being absolute pixels — at the 720x1280 calibration size
    # it equals MAX_CENTROID_SPREAD_PX exactly. Tuned on
    # swing0_14s.mp4 (Task 4): reference swing ~283 px, walk into frame
    # ~332 px → 305 px splits them (22 px swing margin, 27 px walk margin).
    MAX_CENTROID_SPREAD_FRAC = 305.0 / math.hypot(720, 1280)
    # Absolute fallback (same calibrated value) for feeds that carry no
    # frame shape, e.g. synthetic headless test streams.
    MAX_CENTROID_SPREAD_PX = 305.0

    # Compactness floor: a swing sweeps an arc, so its burst centroids also
    # travel. The cap alone does not reject motion -- in the 2026-12-25
    # garage batch, compact movement bursts cleared every other gate: clip 1
    # f81-90 (ratio 2.25, spread 34 px) was accepted as a swing, and clip 4's
    # walk onto the mat stayed compact (spread ~20-40 px) even though its
    # centroid ended near the ROI. Real swings carry far larger spread, but
    # the margin over walking is thin: the 2026-12-26 replay measured the
    # largest non-swing burst at ~0.133 of the diagonal (clip 1: the
    # flicker-tolerant trailing edge merged a 29-frame walk wander into one
    # burst, spread 134 px on a (492, 878) frame) and the smallest swing at
    # ~0.173 (clip 5, chained history phase, 174 px). At 0.13 the walk
    # cleared the floor by only 3 px and was accepted as a false positive;
    # 0.14 rejects it, and every verified swing still clears by >= 33 px
    # (clip 2: 182-187, clip 5: 174-199, calibration: 286). Absolute
    # fallback for shapeless feeds: 0.14 x hypot(720, 1280) ~= 206 px.
    MIN_CENTROID_SPREAD_FRAC = 0.14
    MIN_CENTROID_SPREAD_PX = 206.0

    # Defaults tuned on swing0_14s.mp4 (Task 4; full evidence table in the
    # design doc). Walks hold S/B below k1=2.0 and never start a burst; the
    # reference swing (f190-242, peak f230) clears every gate with these
    # values, while the walk burst (f101-139, spread 332 px) and the
    # approach burst (f162-182, spread 586 px) are rejected by the spread
    # cap above. k2=2.0 was rejected: it merged the approach ramp into a
    # premature 20-frame burst (f162-181) that passed every gate.
    def __init__(self, fps, k1=2.0, k2=1.9, burst_max_sec=2.5,
                 quiet_min_sec=0.15, cooldown_sec=3.0, baseline_window_sec=10.0,
                 smooth_window=9):
        self._fps = float(fps)
        self._k1 = float(k1)
        self._k2 = float(k2)
        # Time constants -> frame counts (round, min 1 so nothing degenerates).
        self._burst_max_frames = max(1, int(round(burst_max_sec * self._fps)))
        self._quiet_min_frames = max(1, int(round(quiet_min_sec * self._fps)))
        self._cooldown_frames = max(0, int(round(cooldown_sec * self._fps)))
        self._baseline_len = max(1, int(round(baseline_window_sec * self._fps)))
        self._smooth_window = max(1, int(smooth_window))

        self._history = deque(maxlen=self._baseline_len)
        self._smooth_buf = deque(maxlen=self._smooth_window)

        # Frame counter; update() is called once per frame, first frame = 0.
        self._frame = 0
        # Latest (h, w) seen via FrameMotion.shape; None until a shaped
        # frame arrives. Drives the resolution-scaled compactness cap.
        self._frame_shape: tuple[int, int] | None = None
        # Start frame of the most recent accepted event (cooldown anchor).
        self._last_event_start: int | None = None

        # Burst state (only meaningful while _in_burst is True).
        self._in_burst = False
        self._burst_start = 0
        self._peak_frame = 0
        self._peak_smoothed = 0.0
        self._burst_centroids: list[tuple[int, int] | None] = []

        # Consecutive frames with smoothed below the end threshold k2*B.
        # Used for both the between-burst re-arm gate (can_start) and the
        # in-burst trailing-edge gate (flicker tolerance). Held (neither
        # incremented nor reset) while smoothed sits in the hysteresis zone
        # between k2*B and k1*B, so a gradually rising swing keeps its
        # quiet-gap credit instead of losing it at the threshold.
        self._quiet_run = 0

    def update(self, fm: FrameMotion, ball_present: bool = False) -> SwingEvent | None:
        """Consume one frame's motion; return a SwingEvent on burst end.

        Exactly one event can be returned per call, and only on the frame
        the burst is accepted as finished: after quiet_min_sec of
        consecutive sub-k2*baseline frames (a genuine pause, not a
        single-frame flicker dip). Returns None otherwise, including when
        a burst is rejected by the compactness or cooldown gates.
        """
        # Track the latest frame shape so the compactness cap can scale to
        # the capture resolution (see _finish_burst).
        if fm.shape is not None:
            self._frame_shape = fm.shape
        self._history.append(fm.energy)
        self._smooth_buf.append(fm.energy)
        # Both include the current frame (see class docstring).
        smoothed = float(sum(self._smooth_buf)) / len(self._smooth_buf)
        baseline = float(np.median(self._history))

        k1_b = self._k1 * baseline
        k2_b = self._k2 * baseline

        event = None
        if self._in_burst:
            # --- inside a burst -----------------------------------------
            self._burst_centroids.append(fm.centroid)
            if smoothed > self._peak_smoothed:
                self._peak_smoothed = smoothed
                self._peak_frame = self._frame

            run_len = self._frame - self._burst_start + 1
            if run_len > self._burst_max_frames:
                # Sustained above threshold for too long -> walking/jogging,
                # not a swing. Abort with no event.
                self._in_burst = False
                self._quiet_run = 0
            elif smoothed < k2_b:
                # Trailing-edge candidate. Mains-powered lighting flickers at
                # ~10 Hz at 30 fps capture, and a single flicker frame can
                # pull the 9-frame smoothed value just below k2*B mid-swing
                # (garage batch clip 5, f82: 0.92 < 0.95). Ending on that
                # first frame fragments the swing, and the quiet-gap re-arm
                # gate then blocks the rest of the motion. Require the same
                # quiet gap the re-arm gate uses -- quiet_min_frames
                # consecutive sub-k2 frames -- before accepting the finish.
                self._quiet_run += 1
                if self._quiet_run >= self._quiet_min_frames:
                    event = self._finish_burst(baseline, ball_present)
                    self._in_burst = False
            elif smoothed >= k1_b:
                self._quiet_run = 0
            # else: hysteresis zone (k2*B <= smoothed <= k1*B) -- hold, so a
            # flicker dip does not burn the quiet-gap credit either.
        else:
            # --- between bursts ------------------------------------------
            can_start = smoothed > k1_b and self._quiet_run >= self._quiet_min_frames
            if can_start:
                self._in_burst = True
                self._burst_start = self._frame
                self._peak_frame = self._frame
                self._peak_smoothed = smoothed
                self._burst_centroids = [fm.centroid]
                self._quiet_run = 0
            elif smoothed < k2_b:
                self._quiet_run += 1
            elif smoothed >= k1_b:
                self._quiet_run = 0
            # else: hysteresis zone (k2*B <= smoothed <= k1*B) — hold.

        if event is not None:
            self._last_event_start = event.start_frame

        self._frame += 1
        return event

    def _finish_burst(self, baseline: float, ball_present: bool) -> SwingEvent | None:
        """Acceptance gates + confidence scoring for a just-ended burst.

        baseline is the rolling baseline for the current frame (the same
        value update() computed), used for the peak-ratio confidence term.
        Returns a SwingEvent when the burst qualifies, else None (rejected by
        cooldown, too-few centroids, or the compactness band). Called only
        when _in_burst is True, so burst state is still intact.
        """
        # Cooldown: a new event's start must be at least cooldown_sec after
        # the previous event's start — prevents follow-through / re-peek
        # motion from re-triggering on the same swing.
        if self._last_event_start is not None and \
                self._burst_start - self._last_event_start < self._cooldown_frames:
            return None

        # Compactness band: a swing pivots and sweeps an arc, so its burst
        # centroids travel a characteristic distance; in-place shuffling and
        # reaching stay compact, and a walk translates across the frame.
        # Require at least half the burst frames to carry a centroid, then
        # reject if the spread leaves the band (floor or cap).
        pts = [c for c in self._burst_centroids if c is not None]
        if len(pts) * 2 < len(self._burst_centroids):
            return None
        mx = sum(x for x, _ in pts) / len(pts)
        my = sum(y for _, y in pts) / len(pts)
        spread = max(math.hypot(x - mx, y - my) for x, y in pts)
        # Resolution-scaled cap: fraction of the frame diagonal, so the
        # compactness radius tracks capture size instead of being absolute
        # pixels (a walk spans fewer px at 640x480 than a swing does at
        # 1080p). Absolute fallback when no shaped frame has been seen.
        cap = (self.MAX_CENTROID_SPREAD_FRAC * math.hypot(*self._frame_shape)
               if self._frame_shape is not None else self.MAX_CENTROID_SPREAD_PX)
        if spread > cap:
            return None
        # Floor: reject compact non-swing motion (shifting in place, small
        # steps, reaching) that clears the ratio/duration/cap gates -- see
        # MIN_CENTROID_SPREAD_* above for the garage-batch evidence.
        floor = (self.MIN_CENTROID_SPREAD_FRAC * math.hypot(*self._frame_shape)
                 if self._frame_shape is not None else self.MIN_CENTROID_SPREAD_PX)
        if spread < floor:
            return None

        # Confidence: 0.2 burst detected + peak-ratio term (capped 0.3; full
        # weight at ratio ~5) + 0.2 quiet-gap-validated + 0.2 compactness-
        # validated (both are emission preconditions, so constant here) +
        # 0.2 optional ball evidence. Capped at 1.0.
        ratio = self._peak_smoothed / baseline if baseline > 0 else float("inf")
        conf = 0.2 + min(0.3, 0.06 * ratio) + 0.2 + 0.2
        if ball_present:
            conf += 0.2
        return SwingEvent(start_frame=self._burst_start,
                          end_frame=self._frame,
                          peak_frame=self._peak_frame,
                          confidence=min(1.0, conf))