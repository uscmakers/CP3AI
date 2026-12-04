"""Ordered camera acquisition independent of inference; never silently drop frames."""

import queue
import threading
import time


class FrameCapture:
    def __init__(self, camera, write_frame, capacity=180):
        self.camera = camera
        self.write_frame = write_frame
        self.frames = queue.Queue(maxsize=capacity)
        self.timestamps = [0.]
        self.error = None
        self.finished = threading.Event()
        self.stopping = threading.Event()
        self.thread = None

    def start(self):
        self.started = time.perf_counter()
        self.thread = threading.Thread(target=self._run, name="camera-acquisition", daemon=True)
        self.thread.start()

    def _run(self):
        try:
            while not self.stopping.is_set():
                ok, frame = self.camera.read()
                if not ok:
                    raise RuntimeError("Camera stopped delivering frames")
                timestamp = time.perf_counter() - self.started
                self.write_frame(frame)
                self.timestamps.append(timestamp)
                index = len(self.timestamps) - 1
                try:
                    self.frames.put_nowait((index, timestamp, frame))
                except queue.Full:
                    raise RuntimeError("Analysis backlog reached 180 frames (or configured capacity). "
                                       "Capture stopped; raw frames were saved. Do not trust this run as complete.")
        except Exception as error:
            self.error = error
        finally:
            self.finished.set()

    def read(self, timeout=.01):
        if self.error is not None:
            raise self.error
        try:
            return self.frames.get(timeout=timeout)
        except queue.Empty:
            if self.error is not None:
                raise self.error
            return None

    def stop(self):
        self.stopping.set()
        if self.thread is not None:
            self.thread.join(timeout=5)
            if self.thread.is_alive():
                raise RuntimeError("Camera acquisition did not stop; raw recording may be incomplete")


def recent_fps(timestamps):
    values = timestamps[-60:]
    if len(values) < 2 or values[-1] <= values[0]:
        return None
    return (len(values) - 1) / (values[-1] - values[0])
