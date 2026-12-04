"""Causal, experimental two-state entry evidence. Bounce-outs count as makes.

This rule confirms an evidence pattern, not physical certainty. Image geometry
and observed ball/mask quality remain assumptions. Predictions cannot confirm.
"""

from dataclasses import dataclass

import numpy as np

from cup_geometry import opening_distance, far_side_crossing


@dataclass(frozen=True)
class EntrySettings:
    max_observation_gap: float = .06
    candidate_timeout: float = .3
    area_ratio: float = .5
    minimum_extent_samples: int = 3
    minimum_shrink_steps: int = 2
    near_rim_radius_fraction: float = .5
    minimum_progress_radius_fraction: float = .15
    minimum_mask_inside_fraction: float = .8
    beyond_rim_tolerance_px: float = 2.

    def __post_init__(self):
        values = list(vars(self).values())
        if not all(np.isfinite(value) for value in values):
            raise ValueError("Finite entry settings required")
        if not (0 < self.max_observation_gap <= self.candidate_timeout and 0 < self.area_ratio < 1):
            raise ValueError("Invalid timing or area-ratio setting")
        if self.minimum_extent_samples < 3 or self.minimum_shrink_steps < 2:
            raise ValueError("At least three measurements and two decreases required")
        if not (0 < self.near_rim_radius_fraction <= 1 and 0 < self.minimum_progress_radius_fraction <= 1
                and 0 < self.minimum_mask_inside_fraction <= 1 and self.beyond_rim_tolerance_px >= 0):
            raise ValueError("Invalid geometric settings")


def vertical_radius(opening):
    a, b = np.asarray(opening["axes_px"], float) / 2
    angle = np.radians(opening["angle_deg"])
    return float(np.sqrt((a * np.sin(angle)) ** 2 + (b * np.cos(angle)) ** 2))


class CupEntryRule:
    def __init__(self, openings, settings=None):
        self.openings = openings
        self.settings = settings or EntrySettings()
        if not openings or len({o["cup_id"] for o in openings}) != len(openings):
            raise ValueError("Unique, nonempty snapshot cup geometry required")
        for opening in openings:
            if (np.any(np.asarray(opening["axes_px"]) <= 0)
                    or not np.isfinite([*opening["center_px"], *opening["axes_px"], opening["angle_deg"]]).all()):
                raise ValueError("Positive ellipse diameters required")
        self.last_timestamp = None
        self.reset_shot()

    def reset_shot(self):
        """Game/throw boundary, not inferred from a disappearing detection."""
        self.state = "watching"
        self.previous = None
        self.candidate = None
        self.result_latched = False

    def _end(self, result, reason, timestamp):
        candidate = self.candidate
        event = {"result": result, "cup_id": candidate["opening"]["cup_id"],
                 "entry_frame": candidate["entry_frame"], "entry_timestamp": candidate["started"],
                 "timestamp": timestamp, "reason": reason,
                 "extent_samples": candidate["samples"], "shrink_steps": candidate["shrink_steps"],
                 "area_over_peak": candidate["last_area"] / candidate["peak_area"] if candidate["peak_area"] else None,
                 "policy": "entry counts; retention and bounce-out refinement deferred"}
        self.candidate = None
        self.state = "watching"
        if result == "make":
            self.result_latched = True
        return event

    def _extent_confirmation(self, candidate, point, extent, context, gap):
        radius = vertical_radius(candidate["opening"])
        return (candidate["samples"] >= self.settings.minimum_extent_samples
                and candidate["shrink_steps"] >= self.settings.minimum_shrink_steps
                and candidate["last_area"] / candidate["peak_area"] <= self.settings.area_ratio
                and 0 <= gap <= self.settings.near_rim_radius_fraction * radius
                and point[1] - candidate["entry_y"] >= self.settings.minimum_progress_radius_fraction * radius
                and context["mask_fraction_inside_ellipse"] >= self.settings.minimum_mask_inside_fraction)

    def update(self, timestamp, observation=None, geometry_valid=True):
        if not np.isfinite(timestamp) or (self.last_timestamp is not None and timestamp <= self.last_timestamp):
            raise ValueError("Finite, increasing recording timestamps required")
        events = []
        if self.result_latched:
            self.last_timestamp = timestamp
            return {"state": self.state, "events": [], "result_latched": True}
        # Explicit observed=False rejects predicted/interpolated positions.
        if observation is not None and not observation.get("observed", False):
            observation = None
        if observation is not None and (np.asarray(observation["center"]).shape != (2,) or not np.isfinite(observation["center"]).all()):
            raise ValueError("Finite two-dimensional observed center required")
        self.last_timestamp = timestamp
        valid_cups = ({o["cup_id"]: bool(geometry_valid.get(o["cup_id"], False)) for o in self.openings}
                      if isinstance(geometry_valid, dict) else {o["cup_id"]: bool(geometry_valid) for o in self.openings})
        if not any(valid_cups.values()) or self.candidate is not None and not valid_cups[self.candidate["opening"]["cup_id"]]:
            if self.candidate is not None:
                events.append(self._end("uncertain", "geometry_unverified", timestamp))
            self.previous = None
            return {"state": self.state, "events": events, "result_latched": False}
        if self.candidate is not None:
            if timestamp - self.candidate["last_seen"] > self.settings.max_observation_gap:
                events.append(self._end("uncertain", "observation_gap", timestamp))
                self.previous = None
            elif timestamp - self.candidate["started"] > self.settings.candidate_timeout:
                events.append(self._end("uncertain", "candidate_timeout", timestamp))
        if observation is None:
            return {"state": self.state, "events": events, "result_latched": False}
        point = observation["center"]
        if self.candidate is not None:
            opening = self.candidate["opening"]
            if opening_distance(point, opening) > 1.2:
                events.append(self._end("no_entry", "visible_region_left_candidate_opening", timestamp))
        if self.candidate is None and self.previous is not None and timestamp - self.previous["timestamp"] <= self.settings.max_observation_gap:
            eligible = [o for o in self.openings if valid_cups[o["cup_id"]] and far_side_crossing(self.previous["center"], point, o)]
            opening = min(eligible, key=lambda o: opening_distance(point, o), default=None)
            if opening is not None:
                self.candidate = {"opening": opening, "started": timestamp, "last_seen": timestamp,
                                  "entry_frame": observation.get("frame_index"), "entry_y": point[1],
                                  "samples": 0, "peak_area": 0., "last_area": None, "shrink_steps": 0}
                self.state = "checking_entry"
        if self.candidate is not None:
            candidate = self.candidate
            candidate["last_seen"] = timestamp
            opening = candidate["opening"]
            extent = observation.get("extent") or {}
            context = extent.get("rim_context_by_cup", {}).get(str(opening["cup_id"]))
            valid_extent = (extent.get("status") == "measured" and extent.get("green_pixel_area", 0) > 0
                            and not extent.get("touches_frame_border", False)
                            and extent.get("nearby_component_count", 1) == 1 and context is not None)
            gap = context.get("bottom_to_estimated_near_rim_px") if valid_extent else None
            if gap is not None and gap < -self.settings.beyond_rim_tolerance_px:
                events.append(self._end("no_entry", "visible_mask_passed_near_rim", timestamp))
            elif valid_extent and gap is not None:
                area = extent["green_pixel_area"]
                candidate["samples"] += 1
                candidate["shrink_steps"] = candidate["shrink_steps"] + 1 if candidate["last_area"] is not None and area < candidate["last_area"] else 0
                candidate["last_area"] = area
                candidate["peak_area"] = max(candidate["peak_area"], area)
                confirmed = self._extent_confirmation(candidate, point, extent, context, gap)
                if confirmed:
                    events.append(self._end("make", "observed_rim_aligned_extent_loss", timestamp))
            else:
                # Unmeasured intervening frames cannot count as a shrink trend.
                candidate["last_area"] = None
                candidate["shrink_steps"] = 0
        self.previous = {"timestamp": timestamp, "center": point}
        return {"state": self.state, "events": events, "result_latched": self.result_latched}

    def finish(self):
        if self.candidate is None:
            return []
        return [self._end("uncertain", "recording_ended_before_confirmation", self.last_timestamp)]
