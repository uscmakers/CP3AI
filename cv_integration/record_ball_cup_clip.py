"""Copy into an App Lab app's python/main.py to record a short raw-scene clip.

No detector runs here. Outcomes are supplied by a human, never inferred.
"""

import csv
import json
import time
from datetime import datetime, UTC
from pathlib import Path
from uuid import uuid4

import cv2


# Change these before each recording. Keep one attempt per clip.
SETUP_ID = "setup_01"
BALL_COLOR = "green"
CUP_ID = "C1"
OUTCOME = "unreviewed"  # After review: make, bounce_out, miss, or uncertain.
NOTES = ""

RESOLUTION = (640, 480)
REQUESTED_FPS = 90
DURATION_SECONDS = 8
WARMUP_SECONDS = 1
OUTPUT_DIRECTORY = Path("/app/data/recordings")


def record_clip(camera, output_directory=OUTPUT_DIRECTORY):
    clip_id = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ") + "_" + uuid4().hex[:8]
    folder = Path(output_directory) / clip_id
    folder.mkdir(parents=True, exist_ok=False)
    metadata = {
        "clip_id": clip_id,
        "setup_id": SETUP_ID,
        "ball_color": BALL_COLOR,
        "cup_id": CUP_ID,
        "outcome": OUTCOME,
        "notes": NOTES,
        "requested_resolution": list(RESOLUTION),
        "requested_fps": REQUESTED_FPS,
        "playback_fps": REQUESTED_FPS,
        "timestamp_basis": "monotonic seconds after capture returns; not sensor exposure time",
        "codec": "MJPG",
        "status": "starting",
    }
    writer = None
    frame_count = 0
    unavailable_captures = 0
    first_time = None
    last_time = None
    try:
        camera.start()
        warmup_start = time.monotonic()
        while time.monotonic() - warmup_start < WARMUP_SECONDS:
            camera.capture()

        print(f"RECORDING {DURATION_SECONDS} seconds: {folder}", flush=True)
        start = time.monotonic()
        with (folder / "frame_times.csv").open("w", newline="") as file:
            timestamps = csv.writer(file)
            timestamps.writerow(["frame_index", "seconds_since_recording_start"])
            while time.monotonic() - start < DURATION_SECONDS:
                frame = camera.capture()
                captured_at = time.monotonic()
                if frame is None:
                    unavailable_captures += 1
                    continue
                height, width = frame.shape[:2]
                if writer is None:
                    writer = cv2.VideoWriter(
                        str(folder / "video.avi"),
                        cv2.VideoWriter_fourcc(*"MJPG"),
                        REQUESTED_FPS,
                        (width, height),
                    )
                    if not writer.isOpened():
                        raise RuntimeError("Could not open the MJPG video writer")
                    metadata["actual_frame_size"] = [width, height]
                    if not cv2.imwrite(str(folder / "first_frame.png"), frame):
                        raise RuntimeError("Could not save first_frame.png")
                    first_time = captured_at
                elif (width, height) != tuple(metadata["actual_frame_size"]):
                    raise RuntimeError("Camera frame size changed during recording")
                writer.write(frame)
                timestamps.writerow([frame_count, captured_at - start])
                frame_count += 1
                last_time = captured_at

        if frame_count < 2:
            raise RuntimeError("Fewer than two frames captured; inspect camera connection")
        metadata["effective_recorded_fps"] = (frame_count - 1) / (last_time - first_time)
        metadata["status"] = "complete"
    except BaseException as error:
        metadata["status"] = "interrupted" if isinstance(error, KeyboardInterrupt) else "failed"
        metadata["error"] = str(error)
        raise
    finally:
        if writer is not None:
            writer.release()
        try:
            camera.stop()
        finally:
            metadata["frames_written"] = frame_count
            metadata["unavailable_captures"] = unavailable_captures
            with (folder / "metadata.json").open("w") as file:
                json.dump(metadata, file, indent=2)
    print(f"Saved {frame_count} frames; effective recorded FPS: "
          f"{metadata['effective_recorded_fps']:.1f}", flush=True)
    return folder


if __name__ == "__main__":
    from arduino.app_peripherals.camera import Camera

    camera = Camera(resolution=RESOLUTION, fps=REQUESTED_FPS, codec="MJPG")
    record_clip(camera)
