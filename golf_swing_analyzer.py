"""
Golf Swing Analyzer
Main module for detecting and recording golf swings from dual camera setup.
"""

import cv2
import numpy as np
from collections import deque
from datetime import datetime
import os
import time
from swing_detection import MotionAnalyzer, FrameMotion, SwingDetector
try:
    import tkinter as tk
except ImportError:
    # Headless environments (CI, servers without python3-tk) lack tkinter;
    # detection and clip saving don't need a display, so degrade instead of
    # failing at import (the __init__ below falls back to a width).
    tk = None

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
    
    def __init__(self, camera1_id=0, camera2_id=1, output_dir="output", 
                 buffer_seconds=5, cooldown_seconds=3, motion_threshold=500,
                 fps=30, resolution_camera1=(640, 480), resolution_camera2=(640, 480), 
                 post_swing_seconds=2, roi_box=(0.5, 0.8, 0.05, 0.1), downscale_factor=0.3,
                 metrics_writer=None):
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
            roi_box: starts off as (center of box x as % of screen width,
                                    center of box y as % of screen width,
                                    width of box as percentage of screen width,
                                    height of box as percentage of screen height)
            metrics_writer: Optional MetricsWriter (metrics_writer.py). When
                set, heartbeats, events, and (if it logs frames) per-frame
                motion records are appended to its JSONL file.
        """
        self.camera1_id = camera1_id
        self.camera2_id = camera2_id
        self.output_dir = output_dir
        self.buffer_seconds = buffer_seconds
        self.cooldown_seconds = cooldown_seconds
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
        self.frame_count = 0
        self.last_epoch_frame_count = 0
        self.epoch_time = None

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
        """Initialize both cameras with proper settings."""
        self.cap1 = cv2.VideoCapture(self.camera2_id)  # Use better camera as front
        self.cap2 = cv2.VideoCapture(self.camera1_id)
        
        do_max = True
        if do_max:
            self.cap1.set(cv2.CAP_PROP_FRAME_WIDTH, 10000)
            self.cap1.set(cv2.CAP_PROP_FRAME_HEIGHT, 10000)
            self.cap1.set(cv2.CAP_PROP_FPS, 1000)
            max_width1 = int(self.cap1.get(cv2.CAP_PROP_FRAME_WIDTH))
            max_height1 = int(self.cap1.get(cv2.CAP_PROP_FRAME_HEIGHT))
            max_fps1 = int(self.cap1.get(cv2.CAP_PROP_FPS))
            print(f"Max resolution1: {max_width1}x{max_height1} {max_fps1}")

            self.cap2.set(cv2.CAP_PROP_FRAME_WIDTH, 10000)
            self.cap2.set(cv2.CAP_PROP_FRAME_HEIGHT, 10000)
            self.cap2.set(cv2.CAP_PROP_FPS, 1000)
            max_width2 = int(self.cap2.get(cv2.CAP_PROP_FRAME_WIDTH))
            max_height2 = int(self.cap2.get(cv2.CAP_PROP_FRAME_HEIGHT))
            max_fps2 = int(self.cap2.get(cv2.CAP_PROP_FPS))
            print(f"Max resolution1: {max_width2}x{max_height2} {max_fps2}")

            self.resolution_camera1 = (max_width1, max_height1)
            self.resolution_camera2 = (max_width2, max_height2)
        else:
            # Set camera properties for camera 1
            self.cap1.set(cv2.CAP_PROP_FRAME_WIDTH, self.resolution_camera1[0])
            self.cap1.set(cv2.CAP_PROP_FRAME_HEIGHT, self.resolution_camera1[1])
            self.cap1.set(cv2.CAP_PROP_FPS, self.fps)
            
            # Set camera properties for camera 2
            self.cap2.set(cv2.CAP_PROP_FRAME_WIDTH, self.resolution_camera2[0])
            self.cap2.set(cv2.CAP_PROP_FRAME_HEIGHT, self.resolution_camera2[1])
            self.cap2.set(cv2.CAP_PROP_FPS, self.fps)
        
        # Verify cameras are opened
        if not self.cap1.isOpened():
            raise RuntimeError(f"Cannot open camera {self.camera1_id}")
        if not self.cap2.isOpened():
            raise RuntimeError(f"Cannot open camera {self.camera2_id}")
        
        print(f"Cameras initialized: {self.camera1_id} and {self.camera2_id}")

        center_x = int(self.resolution_camera1[0] * self.roi_box[0])
        center_y = int(self.resolution_camera1[1] * self.roi_box[1])
        self.roi_box = (center_x - int((self.resolution_camera1[0] * self.roi_box[2]) / 2),
                        center_y - int((self.resolution_camera1[1] * self.roi_box[3]) / 2),
                        center_x + int((self.resolution_camera1[0] * self.roi_box[2]) / 2),
                        center_y + int((self.resolution_camera1[1] * self.roi_box[3]) / 2))
        print(self.roi_box)
    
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
        
        x1, y1, x2, y2 = self.roi_box

        #print(h1, w1, h2, w2, x1, y1, x2, y2)
        cv2.rectangle(frame1, (x1, y1), (x2, y2), (0,255,0), 2)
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
    
    def save_swing_video(self):
        """Save the recorded swing as a video file."""
        if not self.recording_frames1 or not self.recording_frames2:
            print("No frames to save")
            return
        
        # Generate filename with timestamp
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        output_path = os.path.join(self.output_dir, f"swing_{timestamp}.mp4")
        
        # Get frame dimensions
        sample_frame = self.combine_frames_side_by_side(
            self.recording_frames1[0], 
            self.recording_frames2[0]
        )
        height, width = sample_frame.shape[:2]
        
        # Create video writer
        fourcc = cv2.VideoWriter_fourcc(*'mp4v')
        out = cv2.VideoWriter(output_path, fourcc, self.fps, (width, height))
        
        # Write frames
        for frame1, frame2 in zip(self.recording_frames1, self.recording_frames2):
            combined = self.combine_frames_side_by_side(frame1, frame2)
            out.write(combined)
        
        out.release()
        
        duration = len(self.recording_frames1) / self.fps
        print(f"Saved swing video: {output_path} ({duration:.2f} seconds, {len(self.recording_frames1)} frames)")
        
    def process_frame(self):
        """Process a single frame from both cameras."""
        # Read frames
        ret1, frame1 = self.cap1.read()
        ret2, frame2 = self.cap2.read()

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
        event = self._process_motion(fm.energy, fm.centroid, shape=fm.shape)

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
            self.events.append(event)
            if self.metrics_writer is not None:
                self.metrics_writer.write_event(event,
                                                 emit_index=len(self.events) - 1)
        return event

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

        try:
            self.initialize_cameras()
            print("Golf Swing Analyzer started. Press 'q' to quit.")
            print(f"Monitoring cameras {self.camera1_id} and {self.camera2_id}...")
            print(f"Output directory: {self.output_dir}")

            ret1, frame1 = self.cap1.read()
            ret2, frame2 = self.cap2.read()
            if ret1:
                print(f"Camera 1 frame size: {frame1.shape}")  # (height, width, channels)
            if ret2:
                print(f"Camera 2 frame size: {frame2.shape}")
            
            while True:
                success = self.process_frame()
                if not success:
                    break

                self.frame_count += 1
                current_time = time.time()

                # One deadline check per iteration covers both the display
                # and headless branches (the loop body is shared).
                if deadline is not None and current_time >= deadline:
                    print(f"Duration limit ({duration:g}s) reached; stopping.")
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
                    if self.current_frame1 is not None and self.current_frame2 is not None:
                        # Create display frame from stored frames
                        display_frame = self.combine_frames_side_by_side(
                            self.current_frame1, self.current_frame2)
                        
                        # Add status text
                        status = "RECORDING" if self.is_recording else "MONITORING"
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
                    
        finally:
            self.cleanup()
    
    def cleanup(self):
        """Release resources."""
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
