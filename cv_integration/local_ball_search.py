"""Conservative search proposals, never substitutes predictions for observations."""

from collections import deque
import numpy as np


class LocalBallSearch:
    def __init__(self):
        self.history = deque(maxlen=2)
        self.local_frames = 0

    def reset(self):
        self.history.clear()
        self.local_frames = 0

    def observe(self, point, timestamp):
        if point is None:
            self.reset()
        else:
            self.history.append((float(timestamp), np.asarray(point, dtype=float)))

    def search_box(self, timestamp, bounds):
        # Regular broad searches limit how long a mistaken local track can persist.
        if len(self.history) < 2 or self.local_frames >= 4:
            self.local_frames = 0
            return None
        (t0, p0), (t1, p1) = self.history
        elapsed = timestamp - t1
        if not 0 < t1 - t0 <= .06 or not 0 < elapsed <= .04:
            return None
        velocity = (p1 - p0) / (t1 - t0)
        travel = float(np.linalg.norm(velocity) * elapsed)
        if travel > 40:
            return None
        predicted = p1 + velocity * elapsed
        # Include both the last measurement and prediction, with room for blur/turns.
        margin = 32 + travel
        lo = np.minimum(p1, predicted) - margin
        hi = np.maximum(p1, predicted) + margin
        left, top, right, bottom = bounds
        box = (max(left, int(np.floor(lo[0]))), max(top, int(np.floor(lo[1]))),
               min(right, int(np.ceil(hi[0]))), min(bottom, int(np.ceil(hi[1]))))
        if box[0] >= box[2] or box[1] >= box[3] or box == tuple(bounds):
            return None
        self.local_frames += 1
        return box
