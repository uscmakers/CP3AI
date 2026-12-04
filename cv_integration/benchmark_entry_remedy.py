"""Single V2 structural remedy comparison; no parameter sweep or training."""

from collections import Counter
import json

import cv2
import numpy as np

from benchmark_entry_rule import DATASET, ROOT, compare_reviews, recording_times
from cup_entry_rule import CupEntryRule
from cup_geometry import locate_cup_openings
from rim_entry_remedy import RimEntryRule, RimMotionGuard
from train_appearance_classifier import load_annotations
from visible_ball_extent import green_extent, rim_context

OUTPUT = DATASET / "entry_rule_remedy"


def make_observation(frame, point, index, openings):
    extent, mask = green_extent(frame, point)
    extent["rim_context_by_cup"] = {str(o["cup_id"]): rim_context(mask, o) for o in openings}
    return {"observed": True, "center": point, "frame_index": index, "extent": extent}, mask


def oracle():
    source = json.loads((DATASET / "entry_hypothesis_audit/report.json").read_text())
    labels = load_annotations(dense=True)
    results = {"v1": {}, "v2": {}}
    for clip in source["clips"]:
        identity = clip["clip_id"]
        times = recording_times(identity)
        rules = {"v1": CupEntryRule(clip["openings"]), "v2": RimEntryRule(clip["openings"])}
        events = {name: [] for name in rules}
        capture = cv2.VideoCapture(str(ROOT / "recordings" / identity / "video.avi"))
        try:
            for label in sorted((r for r in labels if r["clip_id"] == identity), key=lambda r: r["frame_index"]):
                index = label["frame_index"]
                observation = None
                if label["status"] == "visible":
                    capture.set(cv2.CAP_PROP_POS_FRAMES, index)
                    ok, frame = capture.read()
                    if not ok:
                        raise RuntimeError(label["id"])
                    observation, _ = make_observation(frame, label["center_px"], index, clip["openings"])
                for name, rule in rules.items():
                    events[name].extend(rule.update(times[index], observation)["events"])
            for name, rule in rules.items():
                events[name].extend(rule.finish())
                results[name][identity] = {"events": events[name], "recording_result": "make" if rule.result_latched else "uncertain"}
        finally:
            capture.release()
    return results


def detectors():
    sources = {}
    for folder in ("recovery_tracking_experiment", "context_tracking_experiment"):
        for path in (DATASET / folder).glob("2026*.json"):
            sources[path.stem] = path
    development = set(json.loads((DATASET / "split.json").read_text())["development"])
    output = {"v1_cached_geometry": {}, "v1_rim_motion": {}, "v2_cached_geometry": {}, "v2_rim_motion": {}}
    for clip, source in sorted(sources.items()):
        if clip not in development:
            raise ValueError("Only development recordings allowed")
        positions = json.loads(source.read_text())["fallback_framewise"]
        times = recording_times(clip)
        if len(positions) != len(times):
            raise ValueError("Incomplete frozen position replay")
        capture = cv2.VideoCapture(str(ROOT / "recordings" / clip / "video.avi"))
        stats = Counter()
        events = {name: [] for name in output}
        rules = None
        try:
            for index, prediction in enumerate(positions):
                ok, frame = capture.read()
                if not ok or prediction["frame_index"] != index or abs(prediction["timestamp"] - times[index]) > 1e-6:
                    raise RuntimeError(f"Frame/time mismatch {clip}:{index}")
                if rules is None:
                    openings = locate_cup_openings(frame)
                    guard = RimMotionGuard(frame, openings)
                    rules = {"v1_cached_geometry": CupEntryRule(openings),
                             "v1_rim_motion": CupEntryRule(openings),
                             "v2_cached_geometry": RimEntryRule(openings), "v2_rim_motion": RimEntryRule(openings)}
                observation = None
                mask = np.zeros(frame.shape[:2], np.uint8)
                if prediction["status"] == "observed" and prediction["center"] is not None:
                    observation, mask = make_observation(frame, prediction["center"], index, openings)
                motion = guard.observe(frame, times[index], mask)
                stats.update(row["status"] for row in motion.values())
                cached_valid = prediction["geometry_state"] == "consistent"
                # Never override a suspected camera/global geometry displacement.
                per_cup_valid = {identifier: row["valid"] and prediction["geometry_state"] != "stale_suspected"
                                 for identifier, row in motion.items()}
                for name, rule in rules.items():
                    valid = per_cup_valid if name.endswith("rim_motion") else cached_valid
                    events[name].extend(rule.update(times[index], observation, valid)["events"])
            if capture.read()[0]:
                raise RuntimeError("Video longer than frozen position source")
            for name, rule in rules.items():
                events[name].extend(rule.finish())
                output[name][clip] = {"events": events[name], "recording_result": "make" if rule.result_latched else "uncertain",
                                      "frames": len(positions), "position_source": str(source)}
            (OUTPUT / (clip + ".json")).write_text(json.dumps({"arms": {name: output[name][clip] for name in output},
                                                              "rim_point_frame_statuses": dict(stats)}, indent=2))
        finally:
            capture.release()
        print(clip, {name: [(e["result"], e["cup_id"], e["entry_frame"]) for e in events[name]] for name in events}, flush=True)
    return output


def main():
    cv2.setNumThreads(1)
    OUTPUT.mkdir(exist_ok=True)
    conditional = oracle()
    (OUTPUT / "oracle.json").write_text(json.dumps(conditional, indent=2))
    replayed = detectors()
    queue = json.loads((DATASET / "visible_extent_audit/entry_review_queue.json").read_text())
    report = {"scope": "Single structural V2 comparison on reused development data, not independent accuracy",
              "changes": "Compact same-shot reference; 3*sqrt(reference_area+area) loss heuristic; two observed samples and a decrease; no 50%/three-sample/half-radius requirement. "
                         "Per-cup reference rim optical flow separates interior appearance change from observable rim motion. "
                         "Unknown/moved rims cannot confirm. Old suspected global motion is never overridden.",
              "fixed_new_settings": {"compact_reference_max_elongation": 1.5, "loss_noise_multiplier": 3,
                                     "minimum_progress_px": 2, "rim_minimum_points": 6, "rim_motion_limit_px": 3},
              "oracle": {name: compare_reviews(results, queue) for name, results in conditional.items()},
              "detector": {name: compare_reviews(results, queue) for name, results in replayed.items()},
              "detector_make_counts": {name: sum(r["recording_result"] == "make" for r in results.values()) for name, results in replayed.items()},
              "limitations": "Heuristics are not calibrated physical visibility or certainty. Masks are green-only; oracle inputs are human-guided. "
                             "Rim motion checks can lack features or confuse adjacent geometry, and do not certify exact ellipse accuracy. "
                             "Nine interactions are reused, with sparse coverage; unreviewed makes are not verified positives. "
                             "No parameter search, detector retraining, label alteration, reserved evaluation, active-app changes, or game scoring integration."}
    report["decision"] = {
        "v2_entry_rule": "rejected" if report["oracle"]["v2"]["nonentries_incorrectly_confirmed"] else "experimental_only",
        "reason": "Recovering entries cannot justify confirming reviewed nonentries. Conditional failures remain failures even when the detector fails to propose them.",
        "rim_motion_guard": "experimental_only; does not establish calibrated rim geometry",
        "active_scoring_changed": False,
    }
    (OUTPUT / "report.json").write_text(json.dumps(report, indent=2))
    print(json.dumps(report, indent=2), flush=True)


if __name__ == "__main__":
    main()
