"""Oracle-guided green extent measurement, NOT a color-general ball detector.

Missing color support is an unavailable measurement, never zero visible area.
Positions must be supplied independently; this module does not infer entry.
"""

import cv2
import numpy as np


def green_extent(frame, center, max_seed_distance=12):
    hsv = cv2.cvtColor(frame, cv2.COLOR_BGR2HSV)
    mask = cv2.inRange(hsv, (35, 80, 50), (85, 255, 255))
    count, labels, stats, centroids = cv2.connectedComponentsWithStats(mask)
    point = np.asarray(center, float)
    candidates = []
    max_side = .25 * min(frame.shape[:2])
    for identifier in range(1, count):
        x, y, width, height, area = stats[identifier]
        if area < 3 or max(width, height) > max_side:
            continue
        # Reject distant boxes before inspecting all component pixels.
        box_distance = np.linalg.norm(np.maximum(np.maximum([x, y] - point, point - [x + width - 1, y + height - 1]), 0))
        if box_distance > max_seed_distance:
            continue
        ys, xs = np.where(labels[y:y + height, x:x + width] == identifier)
        distance = float(np.sqrt(np.min((xs + x - point[0]) ** 2 + (ys + y - point[1]) ** 2)))
        if distance <= max_seed_distance:
            candidates.append((distance, identifier))
    if not candidates:
        return {"status": "unavailable", "green_pixel_area": None, "reason": "no_supported_component_near_point"}, np.zeros_like(mask)
    distance, identifier = min(candidates)
    x, y, width, height, area = map(int, stats[identifier])
    selected = (labels == identifier).astype(np.uint8) * 255
    pixels = np.column_stack(np.nonzero(selected)).astype(float)
    eigenvalues = np.linalg.eigvalsh(np.cov(pixels.T, bias=True))
    elongation = float(np.sqrt(max(eigenvalues[-1], 1e-6) / max(eigenvalues[0], 1e-6)))
    return {"status": "measured", "green_pixel_area": area, "bbox": [x, y, width, height],
            "mask_centroid": centroids[identifier].tolist(), "seed_distance_px": distance,
            "height_over_width": height / width, "nearby_component_count": len(candidates),
            "moment_elongation": elongation,
            "touches_frame_border": bool(x == 0 or y == 0 or x + width == frame.shape[1] or y + height == frame.shape[0]),
            "meaning": "thresholded visible green pixels; not calibrated visible fraction"}, selected


def rim_context(mask, opening):
    ys, xs = np.nonzero(mask)
    if not len(xs):
        return None
    bottom = int(ys.max())
    bottom_x = float(np.median(xs[ys == bottom]))
    return _rim_context(np.column_stack([xs, ys]), bottom_x, bottom, opening)


def rim_contexts(mask, openings):
    """Measure the same visible ball pixels against each cup opening."""
    ys, xs = np.nonzero(mask)
    if not len(xs):
        return {str(opening["cup_id"]): None for opening in openings}
    pixels = np.column_stack([xs, ys])
    bottom = int(ys.max())
    bottom_x = float(np.median(xs[ys == bottom]))
    return {str(opening["cup_id"]): _rim_context(pixels, bottom_x, bottom, opening)
            for opening in openings}


def _rim_context(pixels, bottom_x, bottom, opening):
    center = np.asarray(opening["center_px"], float)
    axes = np.asarray(opening["axes_px"], float) / 2
    angle = np.radians(opening["angle_deg"])
    rotation = np.array([[np.cos(angle), -np.sin(angle)], [np.sin(angle), np.cos(angle)]])
    quadratic = rotation @ np.diag(1 / axes ** 2) @ rotation.T
    points = pixels - center
    radii_squared = np.einsum("ni,ij,nj->n", points, quadratic, points)
    dx = bottom_x - center[0]
    discriminant = (quadratic[0, 1] * dx) ** 2 - quadratic[1, 1] * (quadratic[0, 0] * dx ** 2 - 1)
    near_y = None
    if discriminant >= 0:
        near_y = center[1] + (-quadratic[0, 1] * dx + np.sqrt(discriminant)) / quadratic[1, 1]
    return {"mask_fraction_inside_ellipse": float(np.mean(radii_squared <= 1)),
            "lowest_mask_pixel": [bottom_x, bottom],
            "estimated_near_rim_y_at_bottom_x": float(near_y) if near_y is not None else None,
            "bottom_to_estimated_near_rim_px": float(near_y - bottom) if near_y is not None else None}
