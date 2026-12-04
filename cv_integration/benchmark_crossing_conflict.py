"""Replay a veto for an unresolved earlier projected crossing."""

import json

import cv2
import numpy as np

from cup_entry_rule import EntrySettings
from cup_geometry import opening_distance
from field_test import atomic_json, read_session, verify_freeze
from visible_ball_extent import green_extent, rim_context


def skipped_far_side_crossing(previous, current, opening):
    """Return a projected boundary intersection when one sample skips the far half."""
    a = np.asarray(previous, dtype=float)
    b = np.asarray(current, dtype=float)
    center_y = opening["center_px"][1]
    if b[1] < center_y or b[1] <= a[1]:
        return None
    if opening_distance(a, opening) <= 1 or opening_distance(b, opening) > 1:
        return None
    low, high = 0., 1.
    for _ in range(32):
        mid = (low + high) / 2
        if opening_distance(a + mid * (b - a), opening) > 1:
            low = mid
        else:
            high = mid
    point = a + high * (b - a)
    return point.tolist() if point[1] < center_y else None


def unresolved_crossings(previous, current, returned, openings, settings, visible_mask):
    incoming_gap = current["timestamp"] - previous["timestamp"]
    missing_gap = returned["timestamp"] - current["timestamp"]
    if (incoming_gap > settings.max_observation_gap or missing_gap <= settings.max_observation_gap
            or missing_gap > settings.candidate_timeout):
        return []
    if any(p["geometry_state"] != "consistent" for p in (previous, current, returned)):
        return []
    pending = []
    for opening in openings:
        if opening_distance(returned["center"], opening) > 1:
            continue
        crossing = skipped_far_side_crossing(previous["center"], current["center"], opening)
        if crossing is None or visible_mask(previous) is None:
            continue
        returned_mask = visible_mask(returned)
        if returned_mask is None:
            continue
        context = rim_context(returned_mask, opening)
        if context["mask_fraction_inside_ellipse"] < settings.minimum_mask_inside_fraction:
            continue
        pending.append({"opening": opening, "candidate_frame": current["frame_index"],
                        "candidate_time": current["timestamp"], "known_at": returned["timestamp"],
                        "returned_frame": returned["frame_index"], "gap_seconds": missing_gap,
                        "projected_crossing_px": crossing})
    return pending


def scan_crossings(clip, positions, openings, settings):
    observed = [p for p in positions if p["status"] == "observed" and p["center"] is not None]
    pending = []
    cap = cv2.VideoCapture(str(clip / "video.avi"))

    def visible_mask(observation):
        cap.set(cv2.CAP_PROP_POS_FRAMES, observation["frame_index"])
        ok, raw = cap.read()
        if not ok:
            raise ValueError(f"Cannot decode observed frame in {clip.name}")
        extent, mask = green_extent(raw, observation["center"])
        if extent["status"] != "measured" or extent["nearby_component_count"] != 1 or extent["touches_frame_border"]:
            return None
        return mask

    try:
        for previous, current, returned in zip(observed, observed[1:], observed[2:]):
            pending.extend(unresolved_crossings(previous, current, returned, openings, settings, visible_mask))
    finally:
        cap.release()
    return pending


def conflicting_crossing(event, crossings, brief_events):
    if event is None:
        return None
    for crossing in crossings:
        if crossing["candidate_frame"] >= event["candidate_frame"] or crossing["known_at"] > event["decision_time"]:
            continue
        opening = crossing["opening"]
        if opening_distance(event["cup_center_px"], opening) <= 1:
            continue
        resolved = any(e["cup_id"] == opening["cup_id"] and e["entry_frame"] == crossing["candidate_frame"]
                       and e["result"] == "no_entry" and e["timestamp"] <= event["decision_time"] for e in brief_events)
        if not resolved:
            return crossing
    return None


def main():
    session, manifest = read_session("tonight")
    verify_freeze(manifest)
    root = session / "development_diagnostics"
    cached = json.loads((root / "first_pass/report.json").read_text())
    combined = json.loads((root / "combined_entry_first_confirmation.json").read_text())
    brief = json.loads((root / "reviewed_three/per_cup_comparison.json").read_text())
    brief_events = {r["trial_id"]: r["per_cup_events"] for r in brief["trials"]}
    combined_rows = {r["trial_id"]: r for r in combined["trials"]}
    development = {t["trial_id"] for t in manifest["trials"] if t["subset"] == "development"}
    settings = EntrySettings()
    results = []
    for record in cached["trials"]:
        name = record["trial_id"]
        assert name in development
        pred = json.loads((root / "first_pass" / name / "predictions.json").read_text())
        clip = session / "clips" / record["clip_id"]
        crossings = scan_crossings(clip, pred["positions"], pred["openings"], settings)
        comparison = combined_rows.get(name)
        proposed = comparison["combined"] if comparison else None
        conflict = conflicting_crossing(proposed, crossings, brief_events[name])
        results.append({"trial_id": name, "crossings": crossings, "combined_replay_available": comparison is not None,
                        "original_award": proposed, "guarded_award": None if conflict else proposed,
                        "outcome": "uncertain_competing_cup" if conflict else None, "conflict": conflict})
        print(name, "unresolved crossings", len(crossings), "veto", bool(conflict))
    atomic_json(root / "crossing_conflict_replay.json", {
        "scope": "Projected geometry can only flag uncertainty. Scan of 13 cached development clips, with paired scoring on four reviewed overlaps. Setup B excluded.",
        "trials": results})


if __name__ == "__main__":
    main()
