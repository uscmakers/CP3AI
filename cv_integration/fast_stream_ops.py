"""Fast motion/cup-change operations and an optional smaller camera-motion check."""

import cv2
import numpy as np

from cup_reference_cache import CupReferenceCache
from local_segmentation import segment_local_candidates
from motion_candidates import ProposalSizeLimits

_CLOSE = np.ones((3, 3), np.uint8)
_NEARBY = np.ones((7, 7), np.uint8)


def changed_mask(current, reference):
    """255 wherever any BGR channel differs by more than 25."""
    unchanged = cv2.inRange(cv2.absdiff(current, reference), (0, 0, 0), (25, 25, 25))
    return cv2.bitwise_not(unchanged)


def regions_from_mask(mask, max_area):
    contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    regions = []
    for contour in contours:
        area = cv2.contourArea(contour)
        if not 4 <= area <= max_area:
            continue
        moments = cv2.moments(contour)
        if moments["m00"] == 0:
            continue
        center = (moments["m10"] / moments["m00"], moments["m01"] / moments["m00"])
        regions.append({"center": center, "area": area,
                        "bbox": cv2.boundingRect(contour), "contour": contour})
    return regions


def fast_propose_regions(current, previous, background):
    max_area, max_side = ProposalSizeLimits().pixel_limits(current.shape)
    recent = cv2.morphologyEx(changed_mask(current, previous), cv2.MORPH_CLOSE, _CLOSE)
    if not cv2.countNonZero(recent):
        return []
    changed = cv2.morphologyEx(changed_mask(current, background), cv2.MORPH_CLOSE, _CLOSE)
    nearby = cv2.dilate(recent, _NEARBY)
    appearance = []
    for candidate in regions_from_mask(changed, max_area):
        x, y, width, height = candidate["bbox"]
        # These candidates would fail the common size filter below anyway.
        if candidate["area"] < 5 or max(width, height) > max_side or max(width, height) / max(1, min(width, height)) > 5:
            continue
        nearby_patch = nearby[y:y + height, x:x + width]
        if not cv2.countNonZero(nearby_patch):
            continue
        region = np.zeros((height, width), np.uint8)
        shifted = candidate["contour"] - np.array([[[x, y]]], np.int32)
        cv2.drawContours(region, [shifted], -1, 255, -1)
        if cv2.countNonZero(cv2.bitwise_and(region, nearby_patch)):
            appearance.append(candidate)
    candidates = []
    for candidate in appearance + regions_from_mask(recent, max_area):
        _, _, width, height = candidate["bbox"]
        if not 5 <= candidate["area"] <= max_area:
            continue
        if max(width, height) > max_side or max(width, height) / max(1, min(width, height)) > 5:
            continue
        if any(np.linalg.norm(np.array(c["center"]) - candidate["center"]) < 5 for c in candidates):
            continue
        candidates.append(candidate)
    return candidates


def regions_in_view(proposals, search_box=None):
    """Keep intersecting regions, including candidates straddling the search boundary."""
    if search_box is None:
        return proposals
    left, top, right, bottom = search_box
    return [p for p in proposals if p["bbox"][0] < right and p["bbox"][1] < bottom
            and p["bbox"][0] + p["bbox"][2] > left
            and p["bbox"][1] + p["bbox"][3] > top]


def fast_ball_regions(current, previous, background, search_box=None):
    proposals = regions_in_view(fast_propose_regions(current, previous, background), search_box)
    # The frozen segmenter returns no regions for an empty proposal list.
    return segment_local_candidates(current, background, proposals) if proposals else []


class FastCupReferenceCache(CupReferenceCache):
    def __init__(self, *args, camera_check_scale=1., **kwargs):
        if camera_check_scale not in (1., .5):
            raise ValueError("Camera check scale must be 1 or 0.5")
        super().__init__(*args, **kwargs)
        self.camera_check_scale = camera_check_scale
        self.flow_reference = cv2.resize(self.reference_gray, None, fx=camera_check_scale,
                                        fy=camera_check_scale, interpolation=cv2.INTER_AREA)

    def _camera_shift(self, current_gray):
        if self.camera_check_scale == 1.:
            return super()._camera_shift(current_gray)
        result = self._scaled_camera_shift(current_gray)
        displacement = result["displacement_px"]
        # Recover full-detail evidence when tracking fails or is near the 3 px boundary.
        if displacement is None or 2.5 <= np.linalg.norm(displacement) <= 3.5:
            return super()._camera_shift(current_gray)
        return result

    def _scaled_camera_shift(self, current_gray):
        if self.reference_points is None or len(self.reference_points) < 10:
            return {"status": "insufficient_features", "displacement_px": None}
        scale = self.camera_check_scale
        current = cv2.resize(current_gray, (self.flow_reference.shape[1], self.flow_reference.shape[0]),
                             interpolation=cv2.INTER_AREA)
        reference_points = self.reference_points * scale
        points, status, error = cv2.calcOpticalFlowPyrLK(self.flow_reference, current, reference_points, None)
        if points is None:
            return {"status": "insufficient_features", "displacement_px": None}
        backward, reverse_status, _ = cv2.calcOpticalFlowPyrLK(current, self.flow_reference, points, None)
        if backward is None:
            return {"status": "insufficient_features", "displacement_px": None}
        round_trip = np.linalg.norm((backward - reference_points).reshape(-1, 2), axis=1) / scale
        valid = (status.ravel() > 0) & (reverse_status.ravel() > 0) & (round_trip < 1.5) & (error.ravel() < 30)
        if valid.sum() < 10:
            return {"status": "insufficient_features", "displacement_px": None}
        flow = (points - reference_points).reshape(-1, 2)[valid] / scale
        shift = np.median(flow, axis=0)
        consistency = float(np.mean(np.linalg.norm(flow - shift, axis=1) < 2))
        suspected = bool(np.linalg.norm(shift) > 3 and consistency >= .6)
        return {"status": "translation_suspected" if suspected else "no_consistent_translation",
                "displacement_px": shift.tolist(), "consistent_fraction": consistency,
                "tracked_features": int(valid.sum())}

    def _measure_current(self, current):
        changed = changed_mask(current, self.reference) != 0
        cups = []
        for entry in self.entries:
            left, top, right, bottom = entry["box"]
            region = changed[top:bottom, left:right]
            interior = float(np.mean(region[entry["interior"]]))
            rim = float(np.mean(region[entry["rim"]]))
            cups.append({"cup_id": entry["cup_id"], "interior_change_fraction": interior,
                         "rim_change_fraction": rim, "appearance_changed": interior > .03 or rim > .06})
        return cups
