"""Frozen two-state entry rule: conditional oracle and cached-detector replays."""

from dataclasses import asdict
import csv
import hashlib
import json

import cv2

from audit_entry_hypothesis import ROOT, DATASET
from cup_entry_rule import CupEntryRule, EntrySettings
from cup_geometry import locate_cup_openings
from train_appearance_classifier import load_annotations
from visible_ball_extent import green_extent, rim_context

OUTPUT = DATASET / "entry_rule_experiment"


def recording_times(clip):
    with (ROOT / "recordings" / clip / "frame_times.csv").open() as file:
        return [float(row["seconds_since_recording_start"]) for row in csv.DictReader(file)]


def oracle_replays():
    geometry = json.loads((DATASET / "entry_hypothesis_audit/report.json").read_text())
    extents = json.loads((DATASET / "visible_extent_audit/report.json").read_text())
    annotations = load_annotations(dense=True)
    snapshots = {row["clip_id"]: row["openings"] for row in geometry["clips"]}
    results = {}
    for row in extents["clips"]:
        if row["status"] != "measured":
            continue
        clip = row["clip_id"]
        rule = CupEntryRule(snapshots[clip])
        times = recording_times(clip)
        events = []
        for label in sorted((r for r in annotations if r["clip_id"] == clip), key=lambda r: r["frame_index"]):
            observation = {"observed": True, "center": label["center_px"], "frame_index": label["frame_index"],
                           "extent": row["measurements"].get(label["id"])} if label["status"] == "visible" else None
            events.extend(rule.update(times[label["frame_index"]], observation)["events"])
        events.extend(rule.finish())
        results[clip] = {"events": events, "position_source": "human points, not deployable detector input",
                         "geometry_policy": "conditional assumption: fixed initial ellipses accepted; not human-verified physical geometry",
                         "recording_result": "make" if rule.result_latched else "uncertain"}
    return results


def detector_replays():
    # These are complete causal framewise detector outputs from earlier frozen
    # experiments, not positions selected using labels or the new entry rule.
    sources = {}
    for folder in ("recovery_tracking_experiment", "context_tracking_experiment"):
        for path in sorted((DATASET / folder).glob("2026*.json")):
            sources[path.stem] = path
    split = json.loads((DATASET / "split.json").read_text())
    results = {}
    for clip, source in sorted(sources.items()):
        if clip not in split["development"] or clip in split["evaluation"]:
            raise ValueError("Reserved recordings are excluded")
        positions = json.loads(source.read_text())["fallback_framewise"]
        times = recording_times(clip)
        if len(positions) != len(times):
            raise ValueError("Complete causal position replay required")
        capture = cv2.VideoCapture(str(ROOT / "recordings" / clip / "video.avi"))
        events = []
        rule = None
        invalid_geometry = supported = observed = 0
        try:
            for index, prediction in enumerate(positions):
                ok, frame = capture.read()
                if not ok or prediction["frame_index"] != index or abs(prediction["timestamp"] - times[index]) > 1e-6:
                    raise RuntimeError(f"Frame/time mismatch {clip}:{index}")
                if rule is None:
                    openings = locate_cup_openings(frame)
                    rule = CupEntryRule(openings)
                geometry_valid = prediction["geometry_state"] == "consistent"
                invalid_geometry += int(not geometry_valid)
                observation = None
                if prediction["status"] == "observed" and prediction["center"] is not None:
                    observed += 1
                    extent, mask = green_extent(frame, prediction["center"])
                    supported += int(extent["status"] == "measured")
                    extent["rim_context_by_cup"] = {str(o["cup_id"]): rim_context(mask, o) for o in openings}
                    observation = {"observed": True, "center": prediction["center"], "extent": extent,
                                   "frame_index": index}
                result = rule.update(times[index], observation, geometry_valid)
                events.extend(result["events"])
            if capture.read()[0]:
                raise RuntimeError("Video has more frames than detector replay")
            events.extend(rule.finish())
        finally:
            capture.release()
        results[clip] = {"events": events, "recording_result": "make" if rule.result_latched else "uncertain",
                         "source": str(source), "source_sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
                         "position_source": "frozen fallback_framewise, no human point input",
                         "geometry_policy": "cached causal geometry_state must be consistent",
                         "frames": len(positions), "observed_positions": observed,
                         "supported_extent_measurements": supported, "geometry_unverified_frames": invalid_geometry}
        (OUTPUT / (clip + "_detector.json")).write_text(json.dumps(results[clip], indent=2))
        print(f"Replayed detector inputs {clip}: {len(positions)} frames; events={events}", flush=True)
    return results


def compare_reviews(results, queue, tolerance=.1):
    rows = []
    used = set()
    for item in queue["items"]:
        clip = item["clip_id"]
        if clip not in results or item["label"] not in ("confirmed_entry", "no_entry", "uncertain"):
            continue
        timestamp = recording_times(clip)[item["entry_frame"]]
        options = [(index, event) for index, event in enumerate(results[clip]["events"])
                   if event["cup_id"] == item["cup_id"] and abs(event["entry_timestamp"] - timestamp) <= tolerance
                   and (clip, index) not in used]
        index, event = min(options, key=lambda pair: abs(pair[1]["entry_timestamp"] - timestamp), default=(None, None))
        if event is not None:
            used.add((clip, index))
        rows.append({"id": item["id"], "human_label": item["label"],
                     "rule_result": event["result"] if event is not None else "no_candidate_seen",
                     "reason": event["reason"] if event is not None else "missing_approach_or_measurement_evidence"})
    positives = [row for row in rows if row["human_label"] == "confirmed_entry"]
    negatives = [row for row in rows if row["human_label"] == "no_entry"]
    unreviewed_makes = [{"clip_id": clip, **event} for clip, result in results.items()
                        for index, event in enumerate(result["events"]) if event["result"] == "make" and (clip, index) not in used]
    return {"reviewed_entries": len(positives), "entries_confirmed": sum(row["rule_result"] == "make" for row in positives),
            "reviewed_nonentries": len(negatives), "nonentries_incorrectly_confirmed": sum(row["rule_result"] == "make" for row in negatives),
            "nonentries_cancelled": sum(row["rule_result"] == "no_entry" for row in negatives),
            "unreviewed_make_events": unreviewed_makes, "candidates": rows}


def main():
    cv2.setNumThreads(1)
    OUTPUT.mkdir(exist_ok=True)
    oracle = oracle_replays()
    (OUTPUT / "oracle_replays.json").write_text(json.dumps(oracle, indent=2))
    detector = detector_replays()
    # New entry-policy labels are read only after runtime decisions are made.
    queue_path = DATASET / "visible_extent_audit/entry_review_queue.json"
    queue = json.loads(queue_path.read_text())
    report = {"scope": "Experimental causal entry evidence, not held-out gameplay accuracy",
              "settings": asdict(EntrySettings()), "review_sha256": hashlib.sha256(queue_path.read_bytes()).hexdigest(),
              "oracle_comparison": compare_reviews(oracle, queue), "detector_comparison": compare_reviews(detector, queue),
              "detector_recordings": len(detector), "detector_frames": sum(r["frames"] for r in detector.values()),
              "detector_make_recordings": sum(r["recording_result"] == "make" for r in detector.values()),
              "limitations": "Fixed engineering defaults chosen before replay, no threshold search. Reviewed sample is tiny and already inspected. "
                             "Oracle measurements use human points and assume fixed geometry; detector replay uses cached causal positions and geometry flags. "
                             "Green-only extent support, approximate snapshot cup IDs, uncertainty and missing candidate coverage remain limitations. "
                             "No automatic miss is inferred from missing evidence. Makes are heuristic confirmations, not proof of physical entry. "
                             "No game-engine/hardware integration, detector retraining, label changes, cache changes, or reserved-clip evaluation."}
    (OUTPUT / "report.json").write_text(json.dumps(report, indent=2))
    print(json.dumps(report, indent=2), flush=True)


if __name__ == "__main__":
    main()
