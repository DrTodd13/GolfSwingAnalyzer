"""Swing detection — pure detection logic (no camera I/O, no display).

This module is the detection core consumed by golf_swing_analyzer.py:

- MotionAnalyzer: per-frame motion energy + dominant-blob centroid from a
  grayscale frame (Task 1).
- SwingDetector: rolling baselines, walk-vs-swing discrimination and fusion
  scoring, emitting SwingEvents (Task 2).

Design reference: docs/superpowers/specs/2026-12-10-swing-detection-design.md.
"""

from dataclasses import dataclass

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
    """

    energy: float
    centroid: tuple[int, int] | None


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
            return FrameMotion(energy=0.0, centroid=None)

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
        return FrameMotion(energy=energy, centroid=centroid)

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