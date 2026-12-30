#!/usr/bin/env python3
"""
Command-line entry point: config.py supplies defaults; flags override them.
"""

import argparse

from golf_swing_analyzer import GolfSwingAnalyzer
from metrics_writer import MetricsWriter
import config


def build_parser():
    """Build the CLI argument parser (extracted from main() for testability)."""
    parser = argparse.ArgumentParser(
        description="Run the Golf Swing Analyzer; defaults come from config.py.")
    parser.add_argument("--no-display", action="store_true",
                        help="run headless: no cv2 windows (for SSH/CI runs)")
    parser.add_argument("--duration", type=float, metavar="SEC",
                        help="stop after SEC seconds of wall-clock time")
    parser.add_argument("--metrics", metavar="PATH",
                        help="append JSONL run metrics (heartbeats/events) to PATH")
    parser.add_argument("--metrics-frames", action="store_true",
                        help="also append per-frame motion records (requires --metrics)")
    parser.add_argument("--batch", type=int, metavar="N",
                        help="capture N swings into a per-session directory (forces a display)")
    parser.add_argument("--capture", action="store_true",
                        help="manually label swings with keypresses (forces a display)")
    parser.add_argument("--lm", action="store_true",
                        help="use the SC4 Pro launch monitor as the sole shot trigger")
    parser.add_argument("--lm-address", metavar="MAC",
                        help="connect directly to this BLE address (skip scan)")
    return parser


def main():
    """Run the analyzer with configuration from config.py"""
    parser = build_parser()
    args = parser.parse_args()
    if args.metrics_frames and args.metrics is None:
        parser.error("--metrics-frames requires --metrics")
    if args.batch is not None:
        if args.batch < 1:
            parser.error("--batch must be >= 1")
        if args.no_display:
            parser.error("--batch requires a display (status is on-screen)")
    if args.capture and args.no_display:
        parser.error("--capture requires a display (status is on-screen)")
    # --batch (automatic N-swing recording) and --metrics (a user-supplied
    # metrics path) are both silently discarded in capture mode: dispatch runs
    # run_capture (which ignores batch) and run_capture overwrites the injected
    # metrics_writer with its own features.jsonl. Reject the combinations so a
    # user's intent is never dropped without a word -- mirroring the existing
    # --batch/--no-display and --capture/--no-display rejections.
    if args.capture and args.batch is not None:
        parser.error("--capture cannot be combined with --batch (capture mode labels swings manually)")
    if args.capture and args.metrics is not None:
        parser.error("--capture cannot be combined with --metrics (capture writes its own features.jsonl)")

    print("Starting Golf Swing Analyzer...")
    print(f"Front camera: {config.CAMERA1_ID}")
    print(f"Back camera: {config.CAMERA2_ID}")
    print(f"Output directory: {config.OUTPUT_DIR}")
    print()
    
    metrics_writer = None
    if args.metrics is not None:
        metrics_writer = MetricsWriter(args.metrics,
                                        frames=args.metrics_frames)

    # LM mode: the launch monitor is the sole shot trigger. Constructed lazily
    # so a run without --lm never imports/starts BLE. run()/cleanup() manage
    # its lifecycle (Task 4).
    lm_client = None
    if args.lm:
        from voicecaddie_lm import VoiceCaddieLM
        lm_client = VoiceCaddieLM(address=args.lm_address)

    analyzer = GolfSwingAnalyzer(
        camera1_id=config.CAMERA1_ID,
        camera2_id=config.CAMERA2_ID,
        output_dir=config.OUTPUT_DIR,
        buffer_seconds=config.BUFFER_SECONDS,
        cooldown_seconds=config.COOLDOWN_SECONDS,
        motion_threshold=config.MOTION_THRESHOLD,
        fps=config.FPS,
        resolution_camera1=config.RESOLUTION_CAMERA1,
        resolution_camera2=config.RESOLUTION_CAMERA2,
        post_swing_seconds=config.POST_SWING_SECONDS,
        metrics_writer=metrics_writer,
        batch_count=args.batch if args.batch is not None else 0,
        lm_client=lm_client,
    )
    
    try:
        if args.capture:
            analyzer.run_capture(duration=args.duration)
        else:
            analyzer.run(display=config.DISPLAY_LIVE_FEED and not args.no_display,
                         duration=args.duration)
    except KeyboardInterrupt:
        print("\nStopped by user")
    except Exception as e:
        print(f"Error: {e}")
        import traceback
        traceback.print_exc()
    finally:
        if metrics_writer is not None:
            metrics_writer.close()


if __name__ == "__main__":
    main()
