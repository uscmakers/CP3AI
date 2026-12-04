"""Soft image-coordinate cache features; never veto a candidate inside a cup."""

import cv2
import numpy as np

from cup_geometry import opening_distance

CONTEXT_NAMES = ["cache_context_available", "opening_proximity", "candidate_opening_overlap",
                 "unchanged_opening_pixel_fraction", "opening_interior_change", "opening_rim_change"]


def cache_context_features(current, candidate, cache, observation):
    # Withhold potentially stale context rather than trust old coordinates.
    if cache is None or observation is None or observation["geometry_state"] != "consistent":
        return np.zeros(len(CONTEXT_NAMES))
    opening = min(cache.openings, key=lambda o: opening_distance(candidate["center"], o))
    distance = opening_distance(candidate["center"], opening)
    x, y, width, height = candidate["bbox"]
    region = np.zeros((height, width), np.uint8)
    cv2.drawContours(region, [candidate["contour"] - np.array([[[x, y]]], np.int32)], -1, 255, -1)
    pixels = region > 0
    ellipse = np.zeros_like(region)
    center = tuple((np.array(opening["center_px"]) - [x, y]).tolist())
    cv2.ellipse(ellipse, (center, tuple(opening["axes_px"]), opening["angle_deg"]), 255, -1)
    overlap = pixels & (ellipse > 0)
    difference = np.max(cv2.absdiff(current[y:y + height, x:x + width],
                                   cache.reference[y:y + height, x:x + width]), axis=2)
    denominator = max(1, int(pixels.sum()))
    context = next(c for c in observation["cups"] if c["cup_id"] == opening["cup_id"])
    return np.array([1., np.exp(-.5 * min(distance, 6.) ** 2), overlap.sum() / denominator,
                     np.count_nonzero(overlap & (difference <= 25)) / denominator,
                     context["interior_change_fraction"], context["rim_change_fraction"]], dtype=float)
