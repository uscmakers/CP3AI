"""Assign the gantry's triangle_10 IDs to a full rack in image coordinates."""

from itertools import combinations, permutations

import cv2
import numpy as np


from cup_geometry import locate_cup_openings


# IDs run from the bottom-left end of the wide row toward its opposite end.
_SLOTS = np.float32([(column + row / 2, row)
                     for row in range(4) for column in range(4 - row)])
_ANCHOR_IDS = [0, 3, 9, 5]


def _project(transform):
    return cv2.perspectiveTransform(_SLOTS.reshape(1, -1, 2), transform)[0]


def _tip_indices(centers):
    triangles = np.array(list(combinations(range(len(centers)), 3)))
    vertices = centers[triangles]
    a = vertices[:, 1] - vertices[:, 0]
    b = vertices[:, 2] - vertices[:, 0]
    areas = np.abs(a[:, 0] * b[:, 1] - a[:, 1] * b[:, 0])
    best = areas.argmax()
    return triangles[best], areas[best]


def assign_rack_ids(openings, corners):
    """Return copies in ID order. Corners are image positions for cup 9 and cup 0."""
    if len(openings) != 10:
        raise ValueError(f"Rack numbering needs 10 openings; found {len(openings)}")

    centers = np.float32([opening["center_px"] for opening in openings])
    clicks = np.float32(corners).reshape(2, 2)
    if not np.isfinite(centers).all() or not np.isfinite(clicks).all():
        raise ValueError("Rack centers and corner clicks must be finite")

    distances = np.linalg.norm(centers[:, None] - centers, axis=2)
    np.fill_diagonal(distances, np.inf)
    pitch = float(np.median(distances.min(axis=1)))
    tips, area = _tip_indices(centers)
    click_distances = np.linalg.norm(clicks[:, None] - centers[tips], axis=2)
    snapped = click_distances.argmin(axis=1)
    if (pitch <= 0 or area < 2 * pitch ** 2 or snapped[0] == snapped[1]
            or np.any(click_distances.min(axis=1) > .6 * pitch)):
        raise ValueError("Select the tips of a full triangular rack, cup 9 first and cup 0 second")

    apex, left = tips[snapped]
    right = next(tip for tip in tips if tip not in (left, apex))
    best = None
    for center in sorted(set(range(10)) - set(tips)):
        # The ten-cup triangle has exactly one interior slot (cup 5).
        transform = cv2.getPerspectiveTransform(_SLOTS[_ANCHOR_IDS], centers[[left, right, apex, center]])
        projected = _project(transform)
        errors = np.linalg.norm(projected[:, None] - centers, axis=2)
        mapping = errors.argmin(axis=1)
        if (len(set(mapping)) != 10 or
                tuple(mapping[_ANCHOR_IDS]) != (left, right, apex, center)):
            continue
        fit, _ = cv2.findHomography(_SLOTS, centers[mapping])
        if fit is None:
            continue
        projected = _project(fit)
        errors = np.linalg.norm(projected[:, None] - centers, axis=2)
        if not np.array_equal(mapping, errors.argmin(axis=1)):
            continue
        residuals = errors[np.arange(10), mapping] / distances.min(axis=1)[mapping]
        worst_error = float(residuals.max())
        if worst_error <= .33 and (best is None or worst_error < best[0]):
            best = worst_error, mapping
    if best is None:
        raise ValueError("The detected openings do not fit the 4-3-2-1 rack")
    return [{**openings[old_index], "cup_id": cup_id} for cup_id, old_index in enumerate(best[1])]


def locate_rack_openings(frame, workspace, min_value):
    x0, y0, x1, y1 = workspace
    openings = locate_cup_openings(frame[y0:y1, x0:x1], min_value=min_value)
    for opening in openings:
        x, y = opening["center_px"]
        opening["center_px"] = [x + x0, y + y0]
    return openings


def rescan_rack_ids(openings, full_rack):
    """Keep the original row direction, or match survivors to known slots."""
    if not 3 <= len(openings) <= 10:
        raise ValueError("Rack scan has too few or too many openings")
    reference = np.asarray([opening["center_px"] for opening in full_rack])
    centers = np.asarray([opening["center_px"] for opening in openings])
    if len(openings) < 10:
        spacing = np.linalg.norm(reference[:, None] - reference, axis=2)
        np.fill_diagonal(spacing, np.inf)
        distances = np.linalg.norm(centers[:, None] - reference, axis=2)
        slots = distances.argmin(axis=1)
        if len(set(slots)) != len(slots) or np.any(distances.min(axis=1) > .35 * spacing.min(axis=0)[slots]):
            raise ValueError("Partial rack does not match existing slots")
        return sorted(({**opening, "cup_id": int(slot)} for opening, slot in zip(openings, slots)),
                      key=lambda opening: opening["cup_id"])

    def directions(left, right, apex):
        edges = np.stack((right - left, apex - (left + right) / 2))
        lengths = np.linalg.norm(edges, axis=1, keepdims=True)
        return edges / np.maximum(lengths, 1e-9)

    previous = directions(*reference[[0, 3, 9]])
    best = None
    tips, _ = _tip_indices(centers)
    for first, last, apex in permutations(tips):
        agreement = (directions(*centers[[first, last, apex]]) * previous).sum(axis=1)
        if np.any(agreement < .8):
            continue
        if best is None or agreement.sum() > best[0]:
            best = agreement.sum(), (centers[apex], centers[first])
    if best is None:
        raise ValueError("Rack orientation changed too far to carry forward the IDs")
    return assign_rack_ids(openings, best[1])


def _maps_agree(first, second, tolerance_px):
    return ([o["cup_id"] for o in first] == [o["cup_id"] for o in second]
            and all(np.linalg.norm(np.subtract(a["center_px"], b["center_px"])) <= tolerance_px
                    for a, b in zip(first, second)))


class IdleRackScanner:
    """Publish stable changes only after three consecutive half-second scans."""

    def __init__(self, openings, workspace, min_value):
        self.current = self.full_rack = openings
        self.workspace = workspace
        self.min_value = min_value
        self.last_scan = float("-inf")
        self.clear_candidate()

    def clear_candidate(self):
        self.candidate = None
        self.hits = 0

    def observe(self, frame, timestamp):
        if timestamp - self.last_scan < .5:
            return None
        self.last_scan = timestamp
        try:
            ordered = rescan_rack_ids(locate_rack_openings(frame, self.workspace, self.min_value),
                                      self.full_rack)
        except ValueError:
            self.clear_candidate()
            return None
        # A ball in a cup can split its bright region and move the fitted center.
        # Compare per-cup area changes to the typical scale change for the rack.
        reference_areas = {o["cup_id"]: np.prod(o["axes_px"]) for o in self.full_rack}
        area_ratios = np.array([np.prod(o["axes_px"]) / reference_areas[o["cup_id"]] for o in ordered])
        relative_areas = area_ratios / np.median(area_ratios)
        if np.any((relative_areas < .72) | (relative_areas > 1.38)):
            self.clear_candidate()
            return None
        if _maps_agree(ordered, self.current, 4.):
            self.clear_candidate()
            return None
        if self.candidate is None or not _maps_agree(ordered, self.candidate, 2.5):
            self.candidate = ordered
            self.hits = 1
        else:
            self.hits += 1
        if self.hits < 3:
            return None
        self.current = ordered
        if len(ordered) == 10:
            self.full_rack = ordered
        self.clear_candidate()
        return ordered


def select_rack_corners(frame):
    """Collect the two orientation anchors on a hands-clear reference frame."""
    name = "Cup numbering"
    clicks = []

    def click(event, x, y, _flags, _param):
        if event == cv2.EVENT_LBUTTONDOWN and len(clicks) < 2:
            clicks.append((x, y))

    cv2.namedWindow(name)
    cv2.setMouseCallback(name, click)
    instructions = ("Click the single tip cup (9)", "Click the bottom-left end of the wide row (0).",
                    "Enter to confirm | r to redo | q to quit")
    try:
        while True:
            preview = frame.copy()
            for point, cup_id in zip(clicks, (9, 0)):
                cv2.circle(preview, point, 7, (0, 255, 0), 2)
                cv2.putText(preview, str(cup_id), (point[0] + 8, point[1]),
                            cv2.FONT_HERSHEY_SIMPLEX, .6, (0, 255, 0), 2)
            cv2.putText(preview, instructions[len(clicks)], (10, 25),
                        cv2.FONT_HERSHEY_SIMPLEX, .55, (255, 255, 255), 2)
            cv2.imshow(name, preview)
            key = cv2.waitKey(20) & 0xff
            if key in (10, 13) and len(clicks) == 2:
                return clicks
            if key == ord("r"):
                clicks.clear()
            if key in (27, ord("q")) or cv2.getWindowProperty(name, cv2.WND_PROP_VISIBLE) < 1:
                raise ValueError("Cup numbering cancelled")
    finally:
        cv2.destroyWindow(name)
