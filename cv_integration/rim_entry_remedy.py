"""V2 evidence rule and per-cup rim-motion guard, both experimental.

No outcome labels, optimized thresholds, or detector retraining. V1 remains
the comparison control. Defaults below are assumptions, not calibrated physics.

REJECTED FOR SCORING: the V2 extent rule falsely confirms two reviewed
nonentries with human-guided centers. Keep this as a reproducible experiment,
not a gameplay replacement. RimMotionGuard is also unvalidated on real rims.
"""

import cv2
import numpy as np

from cup_entry_rule import CupEntryRule


class RimEntryRule(CupEntryRule):
    # A compact reference prevents a long blur streak defining full-ball area.
    maximum_reference_elongation = 1.5
    loss_noise_multiplier = 3.
    minimum_progress_px = 2.

    def _extent_confirmation(self, candidate, point, extent, context, gap):
        area = candidate["last_area"]
        reference = candidate.get("compact_reference_area", 0.)
        if extent.get("moment_elongation", float("inf")) <= self.maximum_reference_elongation:
            reference = max(reference, area)
            candidate["compact_reference_area"] = reference
        # Counting-noise scale is a conservative heuristic, not a calibrated
        # segmentation uncertainty model. No fixed 50% visibility assumption.
        significant_loss = reference > 0 and reference - area > self.loss_noise_multiplier * np.sqrt(reference + area)
        return (candidate["samples"] >= 2 and candidate["shrink_steps"] >= 1
                and significant_loss and gap >= 0
                and point[1] - candidate["entry_y"] >= self.minimum_progress_px
                and context["mask_fraction_inside_ellipse"] >= self.settings.minimum_mask_inside_fraction)


class RimMotionGuard:
    """Track visible reference-rim features, excluding the observed ball mask.

    Appearance changes inside an opening do not invalidate geometry by themselves.
    Insufficient/ambiguous motion evidence remains unknown, not assumed stable.
    """

    def __init__(self, frame, openings, minimum_points=6, displacement_limit=3.):
        self.reference = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
        self.openings = openings
        self.minimum_points = minimum_points
        self.displacement_limit = displacement_limit
        self.points = {}
        self.last_timestamp = None
        self.moved = set()
        # Local rim motion is small. A coarse pyramid lets a distant moving
        # ball influence the patch even after masking the feature center.
        self.flow_options = {"winSize": (15, 15), "maxLevel": 0}
        height, width = frame.shape[:2]
        yy, xx = np.indices((height, width))
        distances = []
        for opening in openings:
            angle = np.radians(opening["angle_deg"])
            dx, dy = xx - opening["center_px"][0], yy - opening["center_px"][1]
            a, b = np.asarray(opening["axes_px"]) / 2
            distances.append(np.sqrt(((np.cos(angle) * dx + np.sin(angle) * dy) / a) ** 2 +
                                     ((-np.sin(angle) * dx + np.cos(angle) * dy) / b) ** 2))
        owner = np.argmin(np.abs(np.stack(distances) - 1), axis=0)
        for index, opening in enumerate(openings):
            mask = (((distances[index] >= .82) & (distances[index] <= 1.22)) & (owner == index)).astype(np.uint8) * 255
            self.points[opening["cup_id"]] = cv2.goodFeaturesToTrack(self.reference, maxCorners=40,
                                                                     qualityLevel=.01, minDistance=3, mask=mask)

    def observe(self, frame, timestamp, ball_mask=None):
        if not np.isfinite(timestamp) or self.last_timestamp is not None and timestamp <= self.last_timestamp:
            raise ValueError("Increasing finite timestamps required")
        self.last_timestamp = timestamp
        current = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
        if current.shape != self.reference.shape:
            raise ValueError("Frame dimensions changed")
        patch_size = self.flow_options["winSize"]
        excluded = np.zeros_like(current) if ball_mask is None else cv2.dilate(ball_mask, np.ones(patch_size, np.uint8))
        statuses = {}
        for opening in self.openings:
            identifier = opening["cup_id"]
            points = self.points[identifier]
            if identifier in self.moved:
                statuses[identifier] = {"status": "moved", "valid": False, "valid_points": 0}
                continue
            if points is None or len(points) < self.minimum_points:
                statuses[identifier] = {"status": "unknown", "valid": False, "valid_points": 0}
                continue
            moved, forward_ok, error = cv2.calcOpticalFlowPyrLK(self.reference, current, points, None, **self.flow_options)
            if moved is None:
                statuses[identifier] = {"status": "unknown", "valid": False, "valid_points": 0}
                continue
            backward, backward_ok, _ = cv2.calcOpticalFlowPyrLK(current, self.reference, moved, None, **self.flow_options)
            if backward is None:
                statuses[identifier] = {"status": "unknown", "valid": False, "valid_points": 0}
                continue
            xy = np.rint(moved[:, 0]).astype(int)
            in_image = (xy[:, 0] >= 0) & (xy[:, 0] < current.shape[1]) & (xy[:, 1] >= 0) & (xy[:, 1] < current.shape[0])
            unoccluded = np.zeros(len(points), bool)
            unoccluded[in_image] = excluded[xy[in_image, 1], xy[in_image, 0]] == 0
            reference_xy = np.rint(points[:, 0]).astype(int)
            unoccluded &= excluded[reference_xy[:, 1], reference_xy[:, 0]] == 0
            good = ((forward_ok.ravel() > 0) & (backward_ok.ravel() > 0) & (error.ravel() < 30)
                    & (np.linalg.norm((backward - points).reshape(-1, 2), axis=1) < 1.5) & unoccluded)
            flow = (moved - points).reshape(-1, 2)[good]
            if len(flow) < self.minimum_points:
                statuses[identifier] = {"status": "unknown", "valid": False, "valid_points": len(flow)}
                continue
            shift = np.median(flow, axis=0)
            coherent = float(np.mean(np.linalg.norm(flow - shift, axis=1) < 2))
            stable = float(np.mean(np.linalg.norm(flow, axis=1) <= self.displacement_limit)) >= .9
            actual_motion = np.linalg.norm(shift) > self.displacement_limit and coherent >= .6
            if actual_motion:
                self.moved.add(identifier)
            statuses[identifier] = {"status": "moved" if actual_motion else "stable" if stable else "unknown",
                                    "valid": bool(stable and not actual_motion), "valid_points": len(flow),
                                    "median_shift_px": shift.tolist(), "coherent_fraction": coherent}
        return statuses
