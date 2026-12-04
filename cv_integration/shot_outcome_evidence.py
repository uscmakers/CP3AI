"""Causal shot evidence from measured motion and newly occupied cup openings."""

from collections import deque

import cv2
import numpy as np

from cup_geometry import opening_distance


class ShotOutcomeEvidence:
    def __init__(self, frame_shape, openings):
        self.openings = openings
        self.interior = {}
        height, width = frame_shape[:2]
        for cup in openings:
            x, y = cup["center_px"]
            radius = max(cup["axes_px"]) / 2
            left, top = max(0, int(x - radius)), max(0, int(y - radius))
            right, bottom = min(width, int(x + radius) + 1), min(height, int(y + radius) + 1)
            ys, xs = np.mgrid[top:bottom, left:right]
            angle = np.deg2rad(cup["angle_deg"])
            dx, dy = xs - x, ys - y
            a, b = np.asarray(cup["axes_px"]) / 2
            inside = ((np.cos(angle) * dx + np.sin(angle) * dy) / a) ** 2
            inside += ((-np.sin(angle) * dx + np.cos(angle) * dy) / b) ** 2
            self.interior[cup["cup_id"]] = (left, top, right, bottom, inside <= .81)
        self.reset()

    def reset(self):
        self.recent = deque(maxlen=8)
        self.flight = None
        self.approached_rack = False
        self.departure = deque()
        self.cleared_at = None
        self.probes = {}
        self.seated = {}

    def _cup_pixels(self, frame, reference, key, hue):
        left, top, right, bottom, inside = self.interior[key]
        patch = frame[top:bottom, left:right]
        baseline = reference[top:bottom, left:right]
        hsv = cv2.cvtColor(patch, cv2.COLOR_BGR2HSV)
        delta_hue = np.abs(hsv[:, :, 0].astype(np.int16) - hue)
        changed = cv2.bitwise_not(cv2.inRange(cv2.absdiff(patch, baseline), (0, 0, 0), (24, 24, 24)))
        mask = inside & (changed != 0) & (np.minimum(delta_hue, 180 - delta_hue) <= 20) & (hsv[:, :, 1] >= 42)
        count, _, stats, centers = cv2.connectedComponentsWithStats(mask.astype(np.uint8))
        if count <= 1:
            return None
        component = 1 + int(np.argmax(stats[1:, cv2.CC_STAT_AREA]))
        _, _, width, height, area = stats[component]
        if area < 18 or min(width, height) < 4 or area / (width * height) < .37:
            return None
        return centers[component] + (left, top)

    def _observe_motion(self, point, track, color, clock):
        if color is not None and len(track) >= 2:
            (previous_time, previous_point), (time, position) = list(track)[-2:]
            dt = time - previous_time
            if .003 <= dt <= .05:
                velocity = (position - previous_point) / dt
                if np.linalg.norm(velocity) >= 350:
                    bgr = np.clip(np.rint(color * 255), 0, 255).astype(np.uint8)
                    hue, saturation, _ = cv2.cvtColor(bgr.reshape(1, 1, 3), cv2.COLOR_BGR2HSV)[0, 0]
                    if saturation >= 22:
                        self.flight = (clock, position, velocity, int(hue))
        distance = min(opening_distance(point, cup) for cup in self.openings)
        if self.recent and clock - self.recent[-1][0] > .06:
            self.recent.clear()
            self.departure.clear()
            if self.cleared_at is None:
                self.approached_rack = False
        self.recent.append((clock, distance))
        if len(self.recent) >= 4 and distance <= 3 and self.recent[0][1] - distance >= 2:
            self.approached_rack = True
        if distance < 2 or (self.departure and distance < self.departure[-1][1] - .35):
            self.departure.clear()
            self.cleared_at = None
        if self.approached_rack and distance >= 2:
            self.departure.append((clock, distance))
            while clock - self.departure[0][0] > .35:
                self.departure.popleft()
            if (len(self.departure) >= 5 and distance >= 5
                    and distance - self.departure[0][1] >= 2.5):
                self.cleared_at = clock

    def update(self, frame, reference, clock, index, point, track, color, valid, pending, entry_checking):
        if not all(valid.values()):
            self.reset()
            return None
        if point is not None:
            self._observe_motion(point, track, color, clock)
        if self.flight is not None and clock - self.flight[0] <= .20:
            _, position, velocity, hue = self.flight
            for cup in self.openings:
                key = cup["cup_id"]
                approach = pending.get(key)
                if approach is not None and approach[1]:
                    self.probes.setdefault(key, (clock, index, hue))
                    continue
                # Recover a short unobserved approach only where measured motion was heading.
                if point is not None:
                    continue
                target = np.asarray(cup["center_px"]) - position
                distance = np.linalg.norm(target)
                if distance >= 10 and (target @ velocity) >= .975 * distance * np.linalg.norm(velocity):
                    self.probes.setdefault(key, (clock, index, hue))
        ready = []
        for cup in self.openings:
            key = cup["cup_id"]
            probe = self.probes.get(key)
            if probe is None:
                continue
            started, frame_index, hue = probe
            # A ball can roll inside the opening before it settles.
            if clock - started > 1. or (point is not None and opening_distance(point, cup) > 2):
                self.probes.pop(key)
                self.seated.pop(key, None)
                continue
            center = self._cup_pixels(frame, reference, key, hue)
            if center is None:
                self.seated.pop(key, None)
                continue
            since, anchor = self.seated.get(key, (clock, center))
            if np.linalg.norm(center - anchor) > .24 * min(cup["axes_px"]):
                since, anchor = clock, center
            self.seated[key] = (since, anchor)
            if clock - since >= .45:
                ready.append((cup, frame_index))
        if len(ready) == 1 and len(self.seated) == 1:
            cup, frame_index = ready[0]
            return {"result": "make", "event": {"branch": "seated_after_approach", "opening_id": cup["cup_id"],
                    "cup_center_px": cup["center_px"], "candidate_frame": frame_index,
                    "decision_time": clock}, "decision_frame": index, "conflict": None}
        if (self.cleared_at is not None and clock - self.cleared_at <= .65
                and not pending and not entry_checking and not self.seated):
            return {"result": "miss", "event": {"branch": "measured_departure", "decision_time": clock},
                    "decision_frame": index, "conflict": None}
        return None
