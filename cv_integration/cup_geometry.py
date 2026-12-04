"""Provisional opening geometry for a fixed view of white-rimmed cups.

This is scene-specific geometry, not a trained cup detector or proof of a make.
The distance transform separates bright openings whose rims touch. Estimated
ellipses describe bright opening regions, not calibrated physical rim planes.
"""

import cv2
import numpy as np


def opening_distance(point, opening):
    """Ellipse-normalized radius: zero at center, one on estimated boundary."""
    axes = np.asarray(opening["axes_px"], dtype=float) / 2
    if np.any(axes <= 0):
        raise ValueError("Opening axes must be positive")
    offset = np.asarray(point, dtype=float) - opening["center_px"]
    angle = np.deg2rad(opening["angle_deg"])
    local = np.array([np.cos(angle) * offset[0] + np.sin(angle) * offset[1],
                      -np.sin(angle) * offset[0] + np.cos(angle) * offset[1]])
    return float(np.linalg.norm(local / axes))


def far_side_crossing(previous, current, opening):
    """Fixed-view screen-up far-side hypothesis, not proof of physical entry."""
    return (opening_distance(previous, opening) > 1 and
            opening_distance(current, opening) <= 1 and
            current[1] < opening["center_px"][1] and current[1] > previous[1])


def locate_cup_openings(frame, min_value=170):
    if not np.isfinite(min_value) or not 0 <= min_value <= 255:
        raise ValueError("Cup brightness cutoff must be between 0 and 255")
    hsv = cv2.cvtColor(frame, cv2.COLOR_BGR2HSV)
    mask = cv2.inRange(hsv, (0, 0, int(min_value)), (179, 80, 255))
    mask = cv2.morphologyEx(mask, cv2.MORPH_OPEN, np.ones((3, 3), np.uint8))
    distance = cv2.distanceTransform(mask, cv2.DIST_L2, 5)
    maxima = ((distance >= cv2.dilate(distance, np.ones((17, 17), np.uint8)) - .01)
              & (distance >= 7)).astype(np.uint8)
    count, labels, _, _ = cv2.connectedComponentsWithStats(maxima)
    height, width = mask.shape
    seeds = []
    for label in range(1, count):
        points = np.argwhere(labels == label)
        row, col = points[np.argmax(distance[points[:, 0], points[:, 1]])]
        radius = float(distance[row, col])
        if min(col, row, width - 1 - col, height - 1 - row) <= radius:
            continue
        seeds.append((float(col), float(row), radius))
    # Consolidate neighboring local maxima belonging to the same opening.
    kept = []
    for seed in sorted(seeds, key=lambda item: -item[2]):
        if all(np.linalg.norm(np.array(seed[:2]) - other[:2]) > max(8, .8 * seed[2])
               for other in kept):
            kept.append(seed)
    if not kept:
        return []
    # Keep the densest connected rack, excluding isolated white scene objects.
    unseen = set(range(len(kept)))
    groups = []
    while unseen:
        group = {unseen.pop()}
        frontier = list(group)
        while frontier:
            i = frontier.pop()
            neighbors = {j for j in unseen
                         if np.linalg.norm(np.array(kept[i][:2]) - kept[j][:2])
                         < 1.65 * (kept[i][2] + kept[j][2])}
            unseen -= neighbors
            group |= neighbors
            frontier.extend(neighbors)
        groups.append(group)
    rack = max(groups, key=len)
    if len(rack) < 3:
        return []
    seeds = [kept[i] for i in rack]
    # Partition the touching bright regions by normalized distance to each seed.
    rows, cols = np.nonzero(mask)
    points = np.column_stack((cols, rows))
    costs = np.stack([np.sum((points - seed[:2]) ** 2, axis=1) / seed[2] ** 2
                      for seed in seeds], axis=1)
    assignment = np.argmin(costs, axis=1)
    openings = []
    for i, seed in enumerate(seeds):
        region = np.zeros_like(mask)
        selected = (assignment == i) & (costs[:, i] < 4)
        region[rows[selected], cols[selected]] = 255
        contours, _ = cv2.findContours(region, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_NONE)
        if not contours:
            continue
        contour = max(contours, key=cv2.contourArea)
        if len(contour) < 5 or cv2.contourArea(contour) < 80:
            continue
        (x, y), (axis_a, axis_b), angle = cv2.fitEllipse(contour)
        if min(axis_a, axis_b) <= 0 or max(axis_a, axis_b) / min(axis_a, axis_b) > 2:
            continue
        if np.linalg.norm(np.array((x, y)) - seed[:2]) > .6 * seed[2]:
            continue
        openings.append({"center_px": [x, y], "axes_px": [axis_a, axis_b],
                         "angle_deg": angle, "seed_radius_px": seed[2]})
    openings.sort(key=lambda opening: (opening["center_px"][1], opening["center_px"][0]))
    for i, opening in enumerate(openings):
        opening["cup_id"] = i
    return openings


def draw_cup_openings(frame, openings):
    canvas = frame.copy()
    for opening in openings:
        center = tuple(opening["center_px"])
        cv2.ellipse(canvas, (center, tuple(opening["axes_px"]), opening["angle_deg"]),
                    (0, 255, 0), 1)
        point = tuple(int(round(v)) for v in center)
        cv2.putText(canvas, str(opening["cup_id"]), point,
                    cv2.FONT_HERSHEY_SIMPLEX, .4, (0, 0, 255), 1)
    return canvas
