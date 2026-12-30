"""JSONL metrics writer for headless / remote runs.

Design: docs/superpowers/specs/2026-12-24-windows-exec-host-design.md §4.
Append-only, line-buffered: every record is flushed before write() returns,
so an SSH disconnect or a crash between iterations still leaves a parsable
file behind. Re-running with the same path appends (JSONL is append-native);
close() on shutdown.

Record schema (one JSON object per line; "type" discriminates):

    heartbeat {"type": "heartbeat", "t": <unix seconds>, "fps": <float>,
               "frame_count": <int>, "is_recording": <bool>}
    event     {"type": "event", "start_frame": <int>, "peak_frame": <int>,
               "end_frame": <int>, "confidence": <float>, "emit_index": <int>,
               "source": "video"|"lm", "lm_metrics": <object> (lm only)}
    frame     {"type": "frame", "index": <int>, "energy": <float>,
               "centroid": [x, y] | null, "spread": <float> | null}

Frame semantics: the detector's burst-spread signal only exists at event
close (swing_detection.SwingDetector), so a per-frame record cannot carry
it directly. `spread` here is a cheap proxy: the Euclidean displacement of
the motion centroid from the previous frame's centroid, in pixels. It is
null when either the current or the remembered previous centroid is
unavailable (extraction failed / warm start); a None centroid does not
overwrite the remembered one, so a single failed extraction does not poison
the next frame's spread.
"""

import json


class MetricsWriter:
    """Append-only JSONL recorder of run metrics.

    frames=False suppresses "frame" records entirely (write_frame becomes a
    no-op), so the analyzer can hook every frame unconditionally and the
    --metrics-frames CLI flag alone decides what lands on disk.
    """

    def __init__(self, path, frames=False):
        self.path = path
        self.frames_enabled = frames
        self._prev_centroid = None  # last valid centroid, for the spread proxy
        # "a" + flush-per-line: a crashed run still leaves every record
        # written so far readable.
        self._fh = open(path, "a", encoding="utf-8")

    def _write(self, record):
        self._fh.write(json.dumps(record) + "\n")
        self._fh.flush()

    def write_heartbeat(self, t, fps, frame_count, is_recording):
        """One heartbeat: liveness timestamp, measured fps, progress."""
        self._write({
            "type": "heartbeat",
            "t": float(t),
            "fps": float(fps),
            "frame_count": int(frame_count),
            "is_recording": bool(is_recording),
        })

    def write_event(self, event, emit_index, source="video", lm_metrics=None):
        """One closed swing. emit_index is the event's position (0-based) in
        analyzer.events, letting a reader join records with the event stream.

        source tags the trigger: "video" (motion detection) or "lm" (launch
        monitor). lm_metrics is the additive SC4 Pro payload (ball_speed,
        carry, ...); it is omitted entirely when None so video-only records
        stay byte-identical to the pre-LM schema.
        """
        record = {
            "type": "event",
            "start_frame": int(event.start_frame),
            "peak_frame": int(event.peak_frame),
            "end_frame": int(event.end_frame),
            "confidence": float(event.confidence),
            "emit_index": int(emit_index),
            "source": str(source),
        }
        if lm_metrics is not None:
            record["lm_metrics"] = dict(lm_metrics)
        self._write(record)

    def write_frame(self, index, energy, centroid):
        """One processed frame (suppressed unless frames=True).

        spread = displacement from the previous frame's centroid (px); null
        when either centroid is None. See the module docstring.
        """
        if not self.frames_enabled:
            return
        spread = None
        if centroid is not None:
            if self._prev_centroid is not None:
                dx = centroid[0] - self._prev_centroid[0]
                dy = centroid[1] - self._prev_centroid[1]
                spread = (dx * dx + dy * dy) ** 0.5
            self._prev_centroid = centroid
        self._write({
            "type": "frame",
            "index": int(index),
            "energy": float(energy),
            "centroid": None if centroid is None else list(centroid),
            "spread": spread,
        })

    def close(self):
        if not self._fh.closed:
            self._fh.close()
