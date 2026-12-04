"""Color-independent motion proposals for a fixed camera.

These are candidate regions, not ball classifications. Moving people and shadows
can also generate proposals. A current-frame classifier/tracker must reject them.
"""

from dataclasses import dataclass

import cv2
import numpy as np


@dataclass(frozen=True)
class ProposalSizeLimits:
    """Broad scene-relative guardrails, not a learned physical ball-size model."""

    max_area_fraction: float = .03
    max_side_fraction: float = .25

    def pixel_limits(self, shape):
        if not (0 < self.max_area_fraction <= 1 and 0 < self.max_side_fraction <= 1):
            raise ValueError("Size fractions must be in (0, 1]")
        height, width = shape[:2]
        return height * width * self.max_area_fraction, min(height, width) * self.max_side_fraction


def prepare_frame(frame):
    return cv2.GaussianBlur(frame, (5, 5), 0)


def generate_motion_candidates(current, reference, threshold=25, min_area=4, max_area=None):
    """Accept already blurred BGR frames; return proposals and the change mask."""
    if max_area is None:
        max_area, _ = ProposalSizeLimits().pixel_limits(current.shape)
    difference = cv2.absdiff(current, reference)
    # Any channel may provide contrast; no particular ball color is selected.
    mask = (np.max(difference, axis=2) > threshold).astype(np.uint8) * 255
    mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, np.ones((3, 3), dtype=np.uint8))
    contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    candidates = []
    for contour in contours:
        area = cv2.contourArea(contour)
        if not min_area <= area <= max_area:
            continue
        moments = cv2.moments(contour)
        if moments["m00"] == 0:
            continue
        center = (moments["m10"] / moments["m00"], moments["m01"] / moments["m00"])
        candidates.append({"center": center, "area": area,
                           "bbox": cv2.boundingRect(contour), "contour": contour})
    return candidates, mask


def generate_motion_gated_candidates(current, previous, background, max_area=None):
    """Use current appearance for centers and recent motion only as a search gate.

    The background must precede the shot. This still assumes a fixed camera;
    it is not a learned classifier and can include changing background objects.
    """
    candidates, appearance_mask = generate_motion_candidates(
        current, background, max_area=max_area)
    _, motion_mask = generate_motion_candidates(current, previous, max_area=max_area)
    nearby_motion = cv2.dilate(motion_mask, np.ones((7, 7), dtype=np.uint8))
    accepted = []
    for candidate in candidates:
        x, y, width, height = candidate["bbox"]
        # A filled appearance contour must intersect recently changed pixels.
        region = np.zeros((height, width), dtype=np.uint8)
        shifted = candidate["contour"] - np.array([[[x, y]]], dtype=np.int32)
        cv2.drawContours(region, [shifted], -1, 255, -1)
        if np.any((region > 0) & (nearby_motion[y:y + height, x:x + width] > 0)):
            accepted.append(candidate)
    return accepted, appearance_mask
