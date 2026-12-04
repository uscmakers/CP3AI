"""Compare rim-aligned clipping evidence with the frozen visible-area rule."""

import json
from unittest.mock import patch

import cv2

import cup_entry_rule
from benchmark_crossing_conflict import skipped_far_side_crossing
from benchmark_entry_remedy import make_observation
from benchmark_entry_rule import DATASET, ROOT, compare_reviews, recording_times
from cup_entry_rule import CupEntryRule, vertical_radius
from cup_geometry import far_side_crossing, opening_distance
from field_test import atomic_json, read_session, verify_freeze
from train_appearance_classifier import load_annotations


class CupWallEntryRule(CupEntryRule):
    def _extent_confirmation(self, candidate, point, extent, context, gap):
        if super()._extent_confirmation(candidate, point, extent, context, gap):
            return True
        radius = vertical_radius(candidate["opening"])
        history = candidate.setdefault("wall_edge_history", [])
        if (not 0 <= gap <= self.settings.near_rim_radius_fraction * radius
                or context["mask_fraction_inside_ellipse"] < self.settings.minimum_mask_inside_fraction):
            history.clear()
            return False
        timestamp = candidate["last_seen"]
        if history and timestamp - history[-1][0] > self.settings.max_observation_gap:
            history.clear()
        history.append((timestamp, extent["bbox"][1], context["lowest_mask_pixel"][1]))
        count = self.settings.minimum_extent_samples
        del history[:-count]
        if len(history) < count or candidate["shrink_steps"] < count - 1:
            return False
        tops = [h[1] for h in history]
        bottoms = [h[2] for h in history]
        # One pixel of edge tolerance for quantization. Missing masks never add evidence.
        clipped = (max(bottoms) - min(bottoms) <= 1 and all(a < b for a, b in zip(tops, tops[1:]))
                   and tops[-1] - tops[0] >= self.settings.minimum_progress_radius_fraction * radius)
        candidate["wall_clipping_confirmed"] = clipped
        return clipped

    def _end(self, result, reason, timestamp):
        if result == "make" and self.candidate.get("wall_clipping_confirmed"):
            reason = "visible_mask_clipped_along_stable_near_edge"
        if self.candidate["last_area"] is None:
            # The frozen event formatter uses a zero peak to omit the area ratio.
            # A missing final mask has no ratio. The candidate is about to be discarded.
            self.candidate["peak_area"] = 0.
        return super()._end(result, reason, timestamp)


def swept_crossing(previous, current, opening):
    return far_side_crossing(previous, current, opening) or skipped_far_side_crossing(previous, current, opening) is not None


def replay(clip_path, openings, inputs):
    rules = {"area_control": CupEntryRule(openings), "wall_clipping": CupWallEntryRule(openings)}
    events = {name: [] for name in rules}
    cap = cv2.VideoCapture(str(clip_path))
    previous_index = -1
    try:
        with patch.object(cup_entry_rule, "far_side_crossing", swept_crossing):
            for index, timestamp, center, valid in inputs:
                if index != previous_index + 1:
                    cap.set(cv2.CAP_PROP_POS_FRAMES, index)
                ok, frame = cap.read()
                if not ok:
                    raise ValueError(f"Cannot decode {clip_path.name} frame {index}")
                previous_index = index
                observation = make_observation(frame, center, index, openings)[0] if center is not None else None
                for name, rule in rules.items():
                    events[name].extend(rule.update(timestamp, observation, valid)["events"])
    finally:
        cap.release()
    return {name: {"events": events[name] + rule.finish(),
                   "recording_result": "make" if rule.result_latched else "uncertain"} for name, rule in rules.items()}


def old_reviewed_comparison():
    queue = json.loads((DATASET / "visible_extent_audit/entry_review_queue.json").read_text())
    clips = {row["clip_id"] for row in queue["items"]}
    geometry = json.loads((DATASET / "entry_hypothesis_audit/report.json").read_text())["clips"]
    labels = load_annotations(dense=True)
    results = {"area_control": {}, "wall_clipping": {}}
    for row in geometry:
        clip = row["clip_id"]
        if clip not in clips:
            continue
        times = recording_times(clip)
        ordered = sorted((x for x in labels if x["clip_id"] == clip), key=lambda x: x["frame_index"])
        inputs = [(r["frame_index"], times[r["frame_index"]], r["center_px"] if r["status"] == "visible" else None, True)
                  for r in ordered]
        for name, result in replay(ROOT / "recordings" / clip / "video.avi", row["openings"], inputs).items():
            results[name][clip] = result
    return {name: compare_reviews(rows, queue) for name, rows in results.items()}


def main():
    cv2.setNumThreads(1)
    session, manifest = read_session("tonight")
    verify_freeze(manifest)
    root = session / "development_diagnostics"
    cached = json.loads((root / "first_pass/report.json").read_text())["trials"]
    valid_ids = {t["trial_id"] for t in manifest["trials"] if t["subset"] == "development"}
    rows = []
    for r in cached:
        name = r["trial_id"]
        assert name in valid_ids
        pred = json.loads((root / "first_pass" / name / "predictions.json").read_text())
        clip = session / "clips" / r["clip_id"]
        inputs = [(o["frame_index"], o["timestamp"], o["center"] if o["status"] == "observed" else None,
                   o["geometry_state"] == "consistent") for o in pred["positions"]]
        arms = replay(clip / "video.avi", pred["openings"], inputs)
        label_file = clip / "ground_truth.json"
        truth = json.loads((label_file if label_file.exists() else clip / "witness_note.json").read_text())
        point = truth.get("receiving_cup_center_px")
        for arm in arms.values():
            for event in arm["events"]:
                if event["result"] == "make" and point is not None:
                    opening = next(o for o in pred["openings"] if o["cup_id"] == event["cup_id"])
                    event["review_click_inside_opening"] = opening_distance(point, opening) <= 1
        rows.append({"trial_id": name, "truth": truth, "label_source": "human_review" if label_file.exists() else "witness_note", "arms": arms})
        print(name, truth["outcome"], {k: v["recording_result"] for k, v in arms.items()}, flush=True)
    old = old_reviewed_comparison()
    atomic_json(root / "cup_wall_entry_experiment.json", {
        "scope": "Same swept candidate arming and global geometry in both arms. The new arm also recognizes a stationary lower mask edge and shrinking upper edge near the rim. Older comparison uses sparse human centers; B excluded.",
        "field_replays": rows, "older_reviewed_comparison": old})
    print({name: {k: v[k] for k in ("entries_confirmed", "nonentries_incorrectly_confirmed")} for name, v in old.items()})


if __name__ == "__main__":
    main()
