"""Image-coordinate cup context. Appearance changes are NOT ball/shot labels.

References are frozen until explicitly rebuilt from a trusted pre-shot frame.
Cup IDs belong to this snapshot, not physical gantry identities. No projection.
"""

import copy
import json
from pathlib import Path

import cv2
import numpy as np

from cup_geometry import locate_cup_openings
from motion_candidates import prepare_frame


class CupReferenceCache:
    def __init__(self, frame, timestamp, openings=None, geometry_interval=10.0):
        if not np.isfinite(timestamp) or not np.isfinite(geometry_interval) or geometry_interval <= 0:
            raise ValueError("Finite reference timestamp and positive interval required")
        self.openings = copy.deepcopy(locate_cup_openings(frame) if openings is None else openings)
        if not self.openings:
            raise ValueError("No cup openings found; cannot create a reference cache")
        if len({o["cup_id"] for o in self.openings}) != len(self.openings):
            raise ValueError("Snapshot cup IDs must be unique")
        self.frame = frame.copy()
        self.reference = prepare_frame(frame)
        self.reference_gray = cv2.cvtColor(self.reference, cv2.COLOR_BGR2GRAY)
        self.captured_at = float(timestamp)
        self.geometry_interval = geometry_interval
        self.last_geometry_check = None
        self.last_consistent_geometry = None
        self.last_timestamp = None
        self.geometry_mismatch = False
        self.camera_motion_suspected = False
        self.rim_change_started = {}
        height, width = frame.shape[:2]
        self.entries = []
        feature_mask = np.full((height, width), 255, np.uint8)
        for opening in self.openings:
            center = np.asarray(opening["center_px"], float)
            axes = np.asarray(opening["axes_px"], float)
            if np.any(axes <= 0) or not np.all(np.isfinite(center)) or not np.all(np.isfinite(axes)):
                raise ValueError("Invalid opening geometry")
            margin = float(max(axes) * .75 + 4)
            left, right = max(0, int(np.floor(center[0] - margin))), min(width, int(np.ceil(center[0] + margin + 1)))
            top, bottom = max(0, int(np.floor(center[1] - margin))), min(height, int(np.ceil(center[1] + margin + 1)))
            if right <= left or bottom <= top:
                raise ValueError("Opening outside image")
            local_center = tuple((center - [left, top]).tolist())
            shape = (bottom - top, right - left)

            def ellipse(scale):
                mask = np.zeros(shape, np.uint8)
                cv2.ellipse(mask, (local_center, tuple((axes * scale).tolist()), opening["angle_deg"]), 255, -1)
                return mask > 0

            interior = ellipse(.8)
            ring = ellipse(1.3) & ~ellipse(.85)
            if not interior.any() or not ring.any():
                raise ValueError("Opening mask is empty")
            self.entries.append({"cup_id": opening["cup_id"], "box": [left, top, right, bottom],
                                 "interior": interior, "rim": ring})
            cv2.ellipse(feature_mask, (tuple(center.tolist()), tuple((axes * 1.7).tolist()),
                                      opening["angle_deg"]), 0, -1)
        # Background feature movement is a camera-translation diagnostic only.
        self.reference_points = cv2.goodFeaturesToTrack(self.reference_gray, maxCorners=120,
                                                        qualityLevel=.01, minDistance=8, mask=feature_mask)

    def _camera_shift(self, current_gray):
        if self.reference_points is None or len(self.reference_points) < 10:
            return {"status": "insufficient_features", "displacement_px": None}
        points, status, error = cv2.calcOpticalFlowPyrLK(self.reference_gray, current_gray,
                                                       self.reference_points, None)
        if points is None:
            return {"status": "insufficient_features", "displacement_px": None}
        backward, reverse_status, _ = cv2.calcOpticalFlowPyrLK(current_gray, self.reference_gray, points, None)
        if backward is None:
            return {"status": "insufficient_features", "displacement_px": None}
        round_trip = np.linalg.norm((backward - self.reference_points).reshape(-1, 2), axis=1)
        valid = (status.ravel() > 0) & (reverse_status.ravel() > 0) & (round_trip < 1.5) & (error.ravel() < 30)
        if valid.sum() < 10:
            return {"status": "insufficient_features", "displacement_px": None}
        flow = (points - self.reference_points).reshape(-1, 2)[valid]
        shift = np.median(flow, axis=0)
        consistency = float(np.mean(np.linalg.norm(flow - shift, axis=1) < 2))
        suspected = bool(np.linalg.norm(shift) > 3 and consistency >= .6)
        return {"status": "translation_suspected" if suspected else "no_consistent_translation",
                "displacement_px": shift.tolist(), "consistent_fraction": consistency,
                "tracked_features": int(valid.sum())}

    def measure_changes(self, frame):
        """Read-only appearance features; no timestamp/state/reference updates."""
        if frame.shape != self.frame.shape:
            raise ValueError("Frame shape changed; rebuild the cache")
        return self._measure_current(prepare_frame(frame))

    def _measure_current(self, current):
        difference = np.max(cv2.absdiff(current, self.reference), axis=2) > 25
        cups = []
        for entry in self.entries:
            left, top, right, bottom = entry["box"]
            changed = difference[top:bottom, left:right]
            interior_fraction = float(np.mean(changed[entry["interior"]]))
            rim_fraction = float(np.mean(changed[entry["rim"]]))
            cups.append({"cup_id": entry["cup_id"], "interior_change_fraction": interior_fraction,
                         "rim_change_fraction": rim_fraction,
                         "appearance_changed": interior_fraction > .03 or rim_fraction > .06})
        return cups

    def observe(self, frame, timestamp, idle=False):
        if frame.shape != self.frame.shape:
            raise ValueError("Frame shape changed; rebuild the cache")
        if (not np.isfinite(timestamp) or timestamp < self.captured_at
                or self.last_timestamp is not None and timestamp <= self.last_timestamp):
            raise ValueError("Observation timestamps must be finite and increase")
        current = prepare_frame(frame)
        camera = self._camera_shift(cv2.cvtColor(current, cv2.COLOR_BGR2GRAY))
        if camera["status"] == "translation_suspected":
            self.camera_motion_suspected = True
        cups = self._measure_current(current)
        for cup in cups:
            rim_fraction = cup["rim_change_fraction"]
            cup_id = cup["cup_id"]
            if rim_fraction > .2:
                self.rim_change_started.setdefault(cup_id, timestamp)
            else:
                self.rim_change_started.pop(cup_id, None)
            duration = float(timestamp - self.rim_change_started[cup_id]) if cup_id in self.rim_change_started else 0.
            cup["persistent_rim_change"] = duration >= .15
            cup["rim_change_duration_seconds"] = duration
        geometry_check = None
        if idle and (self.last_geometry_check is None or timestamp - self.last_geometry_check >= self.geometry_interval):
            detected = locate_cup_openings(frame)
            available = set(range(len(detected)))
            mismatches = []
            for opening in self.openings:
                nearest = min(available, key=lambda j: np.linalg.norm(np.array(detected[j]["center_px"])
                                                                     - opening["center_px"]), default=None)
                if nearest is None:
                    mismatches.append(opening["cup_id"])
                    continue
                available.remove(nearest)
                distance = np.linalg.norm(np.array(detected[nearest]["center_px"]) - opening["center_px"])
                scale_change = np.max(np.abs(np.sort(detected[nearest]["axes_px"]) /
                                             np.sort(opening["axes_px"]) - 1))
                if distance > 3 or scale_change > .2:
                    mismatches.append(opening["cup_id"])
            self.geometry_mismatch = bool(mismatches or len(detected) != len(self.openings))
            self.last_geometry_check = float(timestamp)
            if not self.geometry_mismatch:
                self.last_consistent_geometry = float(timestamp)
            geometry_check = {"detected_openings": len(detected), "mismatched_snapshot_ids": mismatches,
                              "consistent": not self.geometry_mismatch}
        self.last_timestamp = float(timestamp)
        needs_verification = any(c["persistent_rim_change"] for c in cups)
        state = ("stale_suspected" if self.geometry_mismatch or self.camera_motion_suspected else
                 "needs_verification" if needs_verification else
                 "consistent" if self.last_consistent_geometry is not None else "provisional")
        return {"timestamp": float(timestamp), "geometry_state": state, "cups": cups,
                "camera_check": camera, "geometry_check": geometry_check,
                "reference_refreshed": False, "last_geometry_check": self.last_geometry_check}

    def save(self, directory):
        directory = Path(directory)
        directory.mkdir(parents=True, exist_ok=True)
        if not cv2.imwrite(str(directory / "reference_frame.png"), self.frame):
            raise OSError("Cannot save reference frame")
        entries = []
        for opening, entry in zip(self.openings, self.entries):
            left, top, right, bottom = entry["box"]
            name = f"cup_{entry['cup_id']}_reference.png"
            if not cv2.imwrite(str(directory / name), self.frame[top:bottom, left:right]):
                raise OSError(name)
            entries.append({**opening, "patch_box_xyxy": entry["box"], "reference_patch": name})
        metadata = {"coordinate_space": "image_pixels", "frame_size": [self.frame.shape[1], self.frame.shape[0]],
                    "captured_at_recording_seconds": self.captured_at, "geometry_interval_seconds": self.geometry_interval,
                    "last_observation_timestamp": self.last_timestamp,
                    "last_geometry_check_timestamp": self.last_geometry_check,
                    "last_consistent_geometry_timestamp": self.last_consistent_geometry,
                    "geometry_mismatch": self.geometry_mismatch,
                    "camera_motion_suspected": self.camera_motion_suspected,
                    "rim_change_started": [{"cup_id": key, "since": value}
                                           for key, value in self.rim_change_started.items()],
                    "cup_ids": "Snapshot-local only; not physical or gantry identities",
                    "reference_is_verified_empty": False, "openings": entries,
                    "limits": "Appearance change is not ball evidence by itself. No automatic refresh during shots. "
                              "Camera check diagnoses coherent translation only; geometry and illumination checks are heuristic."}
        temporary = directory / "cache.tmp"
        temporary.write_text(json.dumps(metadata, indent=2))
        temporary.replace(directory / "cache.json")

    @classmethod
    def load(cls, directory):
        directory = Path(directory)
        metadata = json.loads((directory / "cache.json").read_text())
        frame = cv2.imread(str(directory / "reference_frame.png"))
        if frame is None:
            raise FileNotFoundError(directory / "reference_frame.png")
        openings = [{key: value for key, value in o.items() if key not in ("patch_box_xyxy", "reference_patch")}
                    for o in metadata["openings"]]
        cache = cls(frame, metadata["captured_at_recording_seconds"], openings,
                    metadata["geometry_interval_seconds"])
        cache.last_timestamp = metadata.get("last_observation_timestamp")
        cache.last_geometry_check = metadata.get("last_geometry_check_timestamp")
        cache.last_consistent_geometry = metadata.get("last_consistent_geometry_timestamp")
        cache.geometry_mismatch = metadata.get("geometry_mismatch", False)
        cache.camera_motion_suspected = metadata.get("camera_motion_suspected", False)
        cache.rim_change_started = {row["cup_id"]: row["since"]
                                    for row in metadata.get("rim_change_started", [])}
        return cache
