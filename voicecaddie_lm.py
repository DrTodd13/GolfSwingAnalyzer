"""VoiceCaddie SC4 Pro launch-monitor client.

This module turns BLE traffic from the SC4 Pro into typed shot events. The
pure core (``ShotInfo``, ``ShotDeduper``) lands first; the BLE lifecycle client
(``VoiceCaddieLM``) is Task 2; shot decoding (``_decode_shot``) is a Task 7
stub until the garage probe reveals the packet layout.

The client architecture (thread + queue + detection-seam integration) is
stable regardless of the unknown packet layout, so the pure parts are built
and tested before the decode is known.
"""
from dataclasses import dataclass


@dataclass(frozen=True)
class ShotInfo:
    """One decoded ball-hit report from the launch monitor.

    ``ball_hit`` gates the clip trigger: only ball-struck shots emit (spec
    decision #2). ``arrival`` is monotonic seconds stamped at decode time and
    lets ``ShotDeduper`` collapse notification bursts. ``metrics`` carries
    every decoded key/value pair — logged additively to the JSONL and overlaid
    on the saved clip (spec decision #4). ``shot_id`` is optional; firmware may
    not carry one, so dedup falls back to the arrival window.
    """

    ball_hit: bool
    arrival: float
    metrics: dict
    shot_id: str | None = None
    confidence: float = 1.0


class ShotDeduper:
    """Collapse repeated notifications for one physical shot into one trigger.

    The SC4 Pro commonly pushes several characteristic updates per event, so a
    single swing can arrive as multiple packets; non-shot changes (battery,
    connection state) also notify. ``should_accept`` rejects a shot when a
    previously accepted shot exists and the new packet is either the same shot
    ID or has no ID (arrival-window fallback) and lands within ``window_sec``.

    The ID-vs-arrival-window mechanism is finalized in Task 7, once the decode
    confirms whether the firmware carries a shot ID; keep this signature stable
    so the seam (Task 4) does not have to change.
    """

    def __init__(self, window_sec: float = 1.5):
        self.window_sec = window_sec
        self._last: ShotInfo | None = None

    def should_accept(self, shot: ShotInfo) -> bool:
        last = self._last
        if (
            last is not None
            and (shot.shot_id == last.shot_id or shot.shot_id is None)
            and shot.arrival - last.arrival < self.window_sec
        ):
            return False
        self._last = shot
        return True