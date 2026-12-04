import queue
import threading
import time
import unittest
from unittest.mock import Mock, patch

from frame_capture import FrameCapture, recent_fps


class FrameCaptureTests(unittest.TestCase):
    def test_acquisition_progresses_without_analysis_and_keeps_order(self):
        reached = threading.Event()
        saved = []

        class Camera:
            count = 0

            def read(self):
                time.sleep(.002)
                self.count += 1
                return True, self.count

        def write(frame):
            saved.append(frame)
            if len(saved) >= 4:
                reached.set()

        capture = FrameCapture(Camera(), write)
        capture.start()
        try:
            self.assertTrue(reached.wait(2), "Capture blocked waiting for analysis")
        finally:
            capture.stop()
        rows = []
        while True:
            try:
                rows.append(capture.frames.get_nowait())
            except queue.Empty:
                break
        self.assertGreaterEqual(len(rows), 4)
        self.assertEqual([r[0] for r in rows], list(range(1, len(saved) + 1)))
        self.assertEqual([r[2] for r in rows], saved)
        self.assertEqual([r[1] for r in rows], capture.timestamps[1:])
        self.assertTrue(all(a < b for a, b in zip(capture.timestamps, capture.timestamps[1:])))

    def test_overflow_is_explicit_and_raw_frame_is_preserved(self):
        camera = Mock()
        camera.read.side_effect = [(True, "first"), (True, "second")]
        saved = []
        capture = FrameCapture(camera, saved.append, capacity=1)
        capture.started = 0.
        with patch("frame_capture.time.perf_counter", side_effect=[.01, .02]):
            capture._run()
        self.assertEqual(saved, ["first", "second"])
        self.assertEqual(capture.timestamps, [0., .01, .02])
        with self.assertRaisesRegex(RuntimeError, "backlog"):
            capture.read()

    def test_recording_failure_stops_acquisition(self):
        camera = Mock()
        camera.read.return_value = (True, "frame")
        capture = FrameCapture(camera, Mock(side_effect=OSError("disk full")))
        capture.started = time.perf_counter()
        capture._run()
        with self.assertRaisesRegex(OSError, "disk full"):
            capture.read()
        self.assertEqual(capture.timestamps, [0.])

    def test_recent_fps_uses_real_times(self):
        self.assertIsNone(recent_fps([0.]))
        self.assertAlmostEqual(recent_fps([0., .01, .02]), 100.)


if __name__ == "__main__":
    unittest.main()
