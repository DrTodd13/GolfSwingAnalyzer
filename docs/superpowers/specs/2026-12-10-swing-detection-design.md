# Swing Detection — Hybrid Fusion Design (2026-12-10)

## Goal
Detect the start/end of a golf swing from a dual-camera stream and save a clip per swing. Practice swings recording is acceptable. Must run in real time on a laptop (≥29.7 fps/frame budget per camera, ~33.6 ms).

## Chosen approach
**Hybrid fusion (Option C).** Combine motion energy (primary signal) + ball evidence (optional boost) + scene cues (temporal context) into a per-frame confidence score. Record on score peaks. Chosen over motion-primary because motion alone cannot distinguish "walking around" from a swing — both produce motion.

## Why motion is the primary signal
Ball scanning found **no clean ball** in `swing0_14s.mp4` at any threshold (Hough + white/yellow blob passes). The struck ball is likely sub-15 px radius and/or occluded. Motion is the only reliable signal: the swing peaks at f228 (t=7.67 s), motion energy 1.94× baseline, localized top-center (x≈280–412, y≈40–304).

Ball evidence is kept as an optional confidence boost, not a gate: if a ball-sized blob appears/disappears near the impact zone, raise confidence; its absence must never block a detection.

## Per-frame pipeline (measured, 720×1280)
| op | ms |
|---|---|
| cvtColor BGR2GRAY | 0.05 |
| absdiff + threshold (full res) | 0.02 |
| morph open (3×3) | 0.11 |
| connectedComponents | 1.30 |
| resize → 90×160 + small diff | 0.05 |
| **total** | **1.53** |

Budget 33.6 ms → **21.9× headroom** on this per-op sum (Task-2 measurement, blob scan now removed). Review measured the full fusion loop end-to-end at **0.757 ms/frame** (~44× headroom) — both figures are recorded; the loop measurement is the operative one. The HSV white/yellow blob scan (0.93 ms) was deleted with `detect_ball` (no clean ball in the reference clip), so ball evidence remains an optional confidence boost with no per-frame scan. Dual-camera doubles the per-frame cost, still fine. No optical flow (would add cost and instability; not needed for this discrimination task).

## Walk-vs-swing discrimination
Walking and swinging both produce motion; the difference is **temporal structure**, not amplitude:

- **Walking**: sustained, moderate energy for many seconds; no sharp peak; large spatial spread (whole body translates); no quiet gap before/after.
- **Swing**: sharp energy burst (backswing→impact→follow-through ≈ 0.5–2 s of elevated energy) with a clear local maximum, followed by relative stillness (address/hold) or a distinct transition.

Discriminator (all cheap, integer/float ops on the small frame):
1. Per-frame motion energy `E = mean|diff_small|`, smoothed over a ~9-frame (0.3 s) rolling window.
2. Baseline `B` = running median of `E` over the last ~10 s (adapts to lighting/illumination drift).
3. A candidate swing requires:
   - `E > k1·B` (peak amplitude, k1 ≈ 2.0),
   - high-energy run length `≤ L_max` (2.5 s worth of frames; tuned in Task 4) — rejects sustained walking,
   - a quiet interval (`E < k2·B`, k2 = 1.9; tuned in Task 4) of `≥ 0.15 s` immediately before the burst OR a still tail after it — walking lacks this structure,
   - burst spatial extent compact: motion-blob centroid path over the burst stays within a bounded region (walking translates the centroid across the frame; a swing pivots in place).
4. Score = weighted sum of (peak amplitude ratio, burst compactness, quiet-gap presence, ball-evidence boost). Record when score crosses a threshold and the burst peaks.

In this clip: walking to position ≈ 3.2–4.3 s (small, sustained — rejected by quiet-gap + compactness), swing burst ≈ 6.8–8.0 s with peak f228 (accepted), moderate tail 8.0–11.0 s (follow-through + walk-away — rejected as separate events by run-length cap).

## Recording logic
On detection: ring buffer of the last ~1.5 s + capture ~1.5 s after the peak → one clip per swing, saved to `output/`. Cooldown between events (3 s) prevents re-triggering on follow-through.

### Tuned constants (Task 4 — measured on swing0_14s.mp4: 416 frames @ 29.74 fps)
| Constant | Value | Frame evidence |
|---|---|---|
| k1 | 2.0 (unchanged) | Static f0–90 holds S/B 0.88–1.14 (no burst); swing ramps above 2.0 → burst starts f190 |
| k2 | 1.9 | Pre-swing dip f183–189: 7 frames with S/B < 1.9·B → quiet credit ≥ 4-frame requirement (3-frame margin). k2 = 2.0 REJECTED: approach ramp merges into a premature burst f162–181 (spread 182.4 px, peak f170) that passes every gate — false positive — via baseline contamination (B 0.271 → ~0.31) |
| burst_max_sec | 2.5 (75 frames) | Swing burst f190–242 = 53 frames (22-frame headroom); 2.0 s (60 fr) leaves no room for a slightly slower swing. Walk (39 fr) and approach (21 fr) bursts are killed by spread anyway, so the cap stays tight |
| quiet_min_sec | 0.15 (4 frames) | Dip supplies 7 frames of credit; 0.5 s (15 fr) exceeds the available credit and blocks every candidate burst |
| cooldown_sec | 3.0 (unchanged) | Inter-burst gaps on this clip are ≫ 90 frames |
| MAX_CENTROID_SPREAD_FRAC | 0.2077 (305 px at the 720×1280 calibration res) | Resolution-relative: cap = frac × frame diagonal, so the gate scales with camera resolution; absolute fallback 305.0 px when no frame shape is supplied. At calibration res: swing centroid spread 282.7 px (22 px margin) vs walk 332.0 px vs approach 586.3 px — gate outcomes unchanged |

Rejected bursts on the reference clip: walk f101–139 (spread 332.0 px > cap), approach f162–182 (spread 586.3 px > cap). With the resolution-relative cap these rejections hold at any resolution that preserves the relative geometry; the absolute 305 px value applies only when no frame shape is supplied.

Result: exactly 1 event — fires f242, peak f230 (reference peak f228; |Δ| = 2 ≤ tolerance 30). Walking windows t < 3.2 s / t > 11.7 s produce no events.

## Offline verification
Run against `swing0_14s.mp4` (no cameras needed; `tests/test_offline_clip.py`; the clip is gitignored, so the test skips cleanly when absent). Asserts **exactly one** event with peak within 30 frames of f228 (t≈7.67 s), that the event does not start inside the known FP bursts (walking f101–139, approach f162–182 — both sit inside the emit window, so the window check alone cannot catch them), and that the emit index stays within the active window (t ∈ [3.2, 11.7] s). With the tuned constants: exactly one event — fires f242, peak f230. `test_swing_clip_saved_end_to_end` additionally guards the save path end-to-end (fake cameras → real `process_frame()` → 210-frame clip on disk).