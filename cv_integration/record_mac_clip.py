"""Preview a Mac camera, then record one clip using the shared recorder."""

import argparse
from pathlib import Path

import cv2

import record_ball_cup_clip as recorder


class MacCamera:
    def __init__(self, index):
        self.index = index
        self.capture_device = None

    def start(self):
        if self.capture_device is not None:
            return
        self.capture_device = cv2.VideoCapture(self.index, cv2.CAP_AVFOUNDATION)
        if not self.capture_device.isOpened():
            self.stop()
            raise RuntimeError(f"Could not open camera {self.index}")
        self.capture_device.set(cv2.CAP_PROP_FRAME_WIDTH, recorder.RESOLUTION[0])
        self.capture_device.set(cv2.CAP_PROP_FRAME_HEIGHT, recorder.RESOLUTION[1])
        self.capture_device.set(cv2.CAP_PROP_FPS, recorder.REQUESTED_FPS)

    def capture(self):
        success, frame = self.capture_device.read()
        return frame if success else None

    def stop(self):
        if self.capture_device is not None:
            self.capture_device.release()
            self.capture_device = None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--camera", type=int, default=0)
    parser.add_argument("--color", default="unknown")
    parser.add_argument("--setup", default="mac_setup_01")
    parser.add_argument("--cup", default="C1")
    args = parser.parse_args()
    recorder.BALL_COLOR = args.color
    recorder.SETUP_ID = args.setup
    recorder.CUP_ID = args.cup
    output = Path(__file__).resolve().parent / "data" / "recordings"
    camera = MacCamera(args.camera)
    try:
        camera.start()
        print("Click the preview: r records an 8-second clip; q quits.", flush=True)
        while True:
            frame = camera.capture()
            if frame is None:
                raise RuntimeError("No camera frame. Close QuickTime and check camera permissions.")
            cv2.imshow("Confirm camera and cup view | r record | q quit", frame)
            key = cv2.waitKey(1) & 0xFF
            if key == ord("q"):
                return
            if key == ord("r"):
                cv2.destroyAllWindows()
                recorder.record_clip(camera, output)
                return
    finally:
        camera.stop()
        cv2.destroyAllWindows()


if __name__ == "__main__":
    main()
