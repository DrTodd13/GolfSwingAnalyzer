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
| HSV white/yellow blob scan | 0.93 |
| **total** | **2.67** |

Budget 33.6 ms → **12.6× headroom**. Dual-camera doubles to ~5.3 ms, still fine. No optical flow (would add cost and instability; not needed for this discrimination task).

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
| MAX_CENTROID_SPREAD_PX | 305.0 | Swing centroid spread 282.7 px (22 px margin) vs walk 332.0 px (27 px margin) vs approach 586.3 px. Grid {250, 300, 350}: 300 PASSes identically; 350 lets walk fire @f139 |

Rejected bursts on the reference clip: walk f101–139 (spread 332.0 px > 305), approach f162–182 (spread 586.3 px > 305).

Result: exactly 1 event — fires f242, peak f230 (reference peak f228; |Δ| = 2 ≤ tolerance 30). Walking windows t < 3.2 s / t > 11.7 s produce no events.

## Offline verification
Run against `swing0_14s.mp4` (no cameras needed, `tests/test_offline_clip.py`): assert ≥ 1 swing event detected with peak within 30 frames of f228 (t≈7.67 s), and that no event fires outside the walking windows (t < 3.2 s, t > 11.7 s). With the tuned constants: exactly one event — fires f242, peak f230.