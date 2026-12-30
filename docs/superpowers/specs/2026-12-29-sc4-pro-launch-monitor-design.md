# SC4 Pro Launch-Monitor Shot Trigger — Design

Date: 2026-12-30 · Status: user answers incorporated — awaiting final approval · Size: project

## Intent

Use the VoiceCaddie SC4 Pro launch monitor as the shot trigger for swing-clip
recording. The monitor detects the ball hit with a 24 GHz Doppler radar and
reports it over a proprietary BLE GATT service. When a ball-struck shot is
detected, the analyzer saves a swing clip from its pre-swing ring buffer —
deterministically, without relying on video motion analysis.

**Why now:** video motion detection is documented as failing in the real
garage setup (`DETECTION_FAILED_TECHNIQUES.md`: 8/8 real swings rejected —
centroid spread 380–440 px vs the ~203 px cap; camera not fixed between
sessions; club head may be invisible). The LM trigger is the deterministic
fix. The user asked for this directly: *"add code to this program to detect if
this launch monitor is present and then connect to it and use it for shot
detection rather than trying to detect it from the video feeds."*

## Decisions (user, 2026-12-30, from the approval form)

1. **No video fallback — the LM is the sole clip trigger.** The program runs
   (cameras, ring buffer, display, heartbeats) but records **no clips** until
   an LM shot arrives. Video motion detection is not a clip trigger in this
   mode. *(My reading of your answer — see Open question #1.)*
2. **Ball-struck gating:** clips fire only on ball-struck shots, if the
   protocol distinguishes them from air shots / practice swings.
3. **Video disabled while the LM is connected:** consistent with #1 — video
   detection never triggers clips in LM mode.
4. **Metrics: log everything + clip overlay (required):** log every metric the
   shot packet carries into the JSONL, and draw them as an overlay on the
   saved clip.

## Goals

- Detect the SC4 Pro at startup; connect if present; use its ball-hit signal as
  the **sole** shot trigger.
- Each ball-struck LM shot saves one swing clip via the existing
  pre-roll/post-roll/save path (no duplication of clip logic).
- Run gracefully without the monitor: the program stays up (cameras, buffer,
  display) but records nothing until an LM shot arrives.
- Log all packet-carried metrics into the metrics JSONL and overlay them on
  the clip.
- Run on the Windows garage laptop (bleak WinRT backend); the same code path
  works on Linux for testing.

## Non-goals

- No phone-app-style UI or live coaching.
- No reverse-engineering of the full GATT protocol beyond what's needed to
  detect a ball-struck shot and read metrics. (Full decode is a discovery step
  done via `lm_probe.py`, not a design commitment.)
- No change to clip contents or save logic — reused as-is; the overlay is
  drawn on top.
- No multi-monitor support (the SC4 Pro allows one central connection; user
  accepted exclusivity).
- No cloud/app integration.
- **No video fallback:** video motion detection does not trigger clips when the
  LM feature is on.

## Anti-goals

- Do not record clips from video motion detection when the LM feature is on.
- Do not block the camera loop on BLE I/O.

## Constraints

- Garage host: Windows laptop `drtod@192.168.1.13`, repo
  `C:\Users\drtod\Documents\github\GolfSwingAnalyzer`, Python 3.12, venv in
  repo root. *(Hostname `DESKTOP-N6U543I` — confirm, Open question #2.)*
- SC4 Pro allows ONE BLE central connection; connecting locks out the phone /
  Voice Caddie S app. User accepted.
- The shot-data protocol is proprietary and undocumented. Packet format is
  unknown until `lm_probe.py` captures real notifications/characteristic
  values in the garage. The probe is built and deployed for this.
- bleak is asyncio-native; the analyzer's main loop is synchronous
  `cv2.VideoCapture` reads. The LM client must run in its own asyncio loop in
  a background thread and communicate via a queue.
- The detection seam is fixed: `process_frame()` → `_process_motion()` →
  `SwingDetector.update()` → `SwingEvent | None` →
  `_begin_swing_recording(event)` → `_advance_swing_recording()` →
  `save_swing_video()`. `SwingEvent` is a frozen dataclass
  `(start_frame, end_frame, peak_frame, confidence)`; only `peak_frame`/
  `confidence` are consumed (logging) — clip content comes from the buffer
  snapshot, not the frame indices.
- Buffer default: `BUFFER_SECONDS=3`, `FPS=30` → 90 frames. The radar tracks
  the ball *before* reporting, so the notification arrives after impact; the
  buffer must cover notification latency + swing duration.

## Approaches

**Chosen — Option A: LM as sole clip trigger; video disabled in LM mode.**
A `VoiceCaddieLM` client runs bleak in a background thread (its own asyncio
loop), pushes decoded ball-struck shot events into a thread-safe
`queue.Queue`, and `process_frame` drains the queue each iteration. When a
fresh shot is pending, it synthesizes a `SwingEvent` and routes it through the
existing `_begin_swing_recording` → post-roll → `save_swing_video` path. Video
motion detection is **not** used as a clip trigger in this mode. The program
runs without the LM (cameras, buffer, display) but records nothing until an LM
shot arrives.

*Why:* the user explicitly wants the LM as the shot trigger, not video — and
video detection is documented as failing in the garage. Gating all recording
on LM presence (rather than falling back to video) matches the stated intent:
the program runs but records no clips until the monitor is present.

**Rejected — Option B (original): LM-primary with video fallback.**
The user rejected video fallback: no clips should be recorded until the LM is
present. Falling back to video would record clips from the failing video path —
exactly the noise this feature exists to eliminate.

**Rejected — Option C: integrate via E6 Connect traffic interception.**
Assumes the user runs E6 Connect in the garage and adds a fragile dependency on
a third-party app's BLE session.

**Noted (not a separate architecture):** the client subscribes to
notify/indicate characteristics *and* polls readable ones (matching the probe),
so it works whether the device pushes events or only exposes state. Committing
to one model before the decode would be a guess.

## Design

### 1. LM client — `voicecaddie_lm.py`

- `VoiceCaddieLM` class: scan → connect → enumerate/subscribe → decode → emit
  ball-struck shot events. Reuses the probe's scan/connect/subscribe
  scaffolding (same bleak calls), but decodes into typed shot events.
- Runs its own asyncio event loop in a daemon thread; communicates out via
  `queue.Queue`. Keeps the synchronous cv2 loop unblocked.
- Connection lifecycle: connect at startup if found; on unexpected disconnect,
  attempt bounded reconnects; expose a `connected` property. If connection
  fails because the device is held by another central (phone), log the clear
  hint the probe already surfaces.
- **Startup-held retry (my call):** if the device is held by another central at
  startup (phone app open), keep retrying in the background until the session
  ends — picking up automatically the moment the user closes the app.
- Decode: once the probe log reveals the shot-packet format,
  `_decode_shot(payload) -> ShotInfo | None` parses it. `ShotInfo` carries a
  **ball-struck flag** (gates the trigger — user decision #2), an **arrival
  timestamp**, and **all decoded metrics** (ball speed, carry, launch angle,
  spin, club, etc. — whatever the packet carries). Until decoded, the trigger
  is the monitor's ball-hit report; metrics are additive.
- **Dedup (my call — requirement fixed, mechanism deferred to decode):** one
  physical shot must collapse to exactly one clip. Devices commonly push
  several characteristic updates per event, and non-shot changes (battery,
  connection state) also notify. The arrival timestamp plus a short dedup
  window (or a shot ID if the packet carries one) collapses notifications for
  one swing into a single trigger; the exact mechanism is chosen at decode.
- **Ball-struck gating (user decision #2):** only ball-struck shots emit a
  trigger event, *if* the protocol distinguishes them. If it cannot, emit on
  the monitor's shot report.

### 2. Integration into the detection seam

- `GolfSwingAnalyzer.__init__` gains an optional `lm_client=None` parameter
  (None = legacy video mode, fully backward compatible and unchanged).
- `process_frame(detect=True)`: in LM mode, drain `lm_client.shot_queue`. For
  each fresh ball-struck shot, synthesize
  `SwingEvent(start_frame=0, end_frame=self.frame_count,
  peak_frame=self.frame_count, confidence=1.0)` and call
  `_begin_swing_recording(event)`. The frame indices are placeholders — clip
  content is the buffer snapshot, so they only affect the metrics log line.
- **LM is the sole trigger:** clips come ONLY from LM shot events. The video
  detection seam (`_process_motion` / `SwingDetector.update`) is **not run** in
  LM mode. Frames still fill the ring buffer (for the LM clip pre-roll) and the
  display still runs; nothing is recorded until an LM shot arrives.
- **Source tagging (my call):** record the trigger source in the metrics event
  record and the clip-save log line, so reliability can be compared later.
- **Stale-shot policy (my call):** `save_swing_video()` blocks the loop while it
  encodes (~1–2 s for a 90–150 frame clip), and the buffer only advances inside
  `process_frame`. A shot that arrives during that block is drained later, when
  its swing may already have left the `BUFFER_SECONDS` window. Policy: at
  drain, snapshot the buffer immediately and discard-with-log any shot older
  than `BUFFER_SECONDS` — a clip that missed the swing is worse than none, since
  it would masquerade as a detection failure. Builder detail: drain the queue
  and snapshot *before* any blocking encode (or move the encode to a worker
  thread) so self-inflicted blocking never ages a shot.
- **Clip overlay (user decision #4 — required):** `save_swing_video` draws the
  shot's metrics as a text overlay on the combined frame. Metrics flow from the
  LM shot event to the save path (carrier is a builder detail — e.g. store the
  current shot's metrics on the instance at `_begin_swing_recording`, or extend
  `SwingEvent` with an additive optional field).

### 3. Buffer sizing for notification latency

The notification arrives *after* impact (radar pre-tracks the ball). When the
event is drained, the buffer holds `[now − BUFFER_SECONDS, now]`, and the swing
is roughly `(notification_latency + swing_duration)` before now.

**Requirement:** `BUFFER_SECONDS ≥ notification_latency + swing_duration + margin`.

Default 3 s is likely tight (a ~2 s swing + ~0.5 s latency = 2.5 s, leaving only
0.5 s margin). **Plan:** measure latency from the probe's Enter-markers vs
shot-packet timestamps, then set `BUFFER_SECONDS` (config) to the measured value
+ margin. *(My call: make it configurable and recommend ~5 s once latency is
known; document the formula in config.py. If shot packets carry no timestamp,
bound latency with the probe's Enter-markers instead — reaction-time-sized,
which over-sizes the buffer but is safe.)*

### 4. Metrics enrichment (user decision #4: log all + overlay)

- **Log all:** append every decoded metric to the metrics JSONL — extend
  `MetricsWriter` with an additive `lm_metrics` dict holding all key-value pairs
  the packet decodes to (not a fixed subset), so existing readers don't break
  and no metric is dropped.
- **Overlay (required):** draw the key flight metrics (ball speed, carry, launch
  angle, spin, club — as decoded) as text on the combined frame in
  `save_swing_video`. Layout is my call: a readable top-left text block scaled
  to the clip resolution; the exact fields depend on what the packet decodes to.

### 5. Entry point / lifecycle

- `run_analyzer.py` gains `--lm` (enable the LM trigger; auto-scan/connect) and
  `--lm-address` (optional direct connect). Default off → legacy video mode
  (unchanged).
- `GolfSwingAnalyzer.run()` starts the LM client thread before the loop;
  `cleanup()` stops it (drain queue → disconnect → join thread), mirroring the
  existing slow-camera-thread pattern.
- Batch mode (`--batch N`) works with LM: each LM shot increments the counter
  through the existing save path.

## Decided by me (check these while reading)

- **Legacy video mode kept** behind `--lm` off (backward compatible); retiring
  it entirely is a separate cleanup if you want that later.
- **Per-frame motion metrics** still log in LM mode (diagnostics); the detector
  that *triggers* clips is what's disabled. Builder may drop them if noisy.
- Stale-shot policy, startup-held retry, dedup requirement, buffer formula, and
  additive `lm_metrics` field — all as marked in the sections above.

## Open questions

1. **Q1 reading — confirm:** I interpreted your answer as "the program runs but
   records no clips until an LM shot arrives; video detection is not a clip
   trigger." Is that right? (This only affects whether `MotionAnalyzer` stays in
   the loop for diagnostics vs being removed entirely — the core design is the
   same either way.)
2. **Host confirm:** is the garage machine the Windows laptop
   `DESKTOP-N6U543I` / `drtod@192.168.1.13`?

## Builder's remaining work

- **Shot-packet decode** (from probe logs): `_decode_shot` is a stub until the
  garage run. This is a discovery dependency, not a design gap — the client
  architecture doesn't depend on the packet layout. The decode determines
  ball-struck gating feasibility, the metric field names, and the dedup
  mechanism.
- **Overlay layout/fields:** depends on which metrics decode.
- Reconnect backoff values; interaction with the batch idle timeout.
- Whether `SwingEvent` frame indices for LM triggers should be derived from the
  buffer (cosmetic; metrics-log only).