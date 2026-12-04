"""Check first-confirmation arbitration using already replayed development clips."""

import argparse
import csv
import hashlib
import json
import math

import cv2

from benchmark_causal_retention import score_window
from benchmark_crossing_conflict import conflicting_crossing
from cup_geometry import locate_cup_openings, opening_distance
from field_test import atomic_json, read_session, verify_freeze
from train_retained_entry import WORKSPACE, measure_clip


def first_confirmation(brief, retained):
    """Latch one event. At the same frame, prefer direct rim-crossing evidence."""
    if brief is None:
        return retained
    if retained is None or brief["decision_time"] <= retained["decision_time"]:
        return brief
    return retained


def retained_openings(clip):
    capture = cv2.VideoCapture(str(clip / "video.avi"))
    try:
        ok, frame = capture.read()
        if not ok:
            raise ValueError(f"Missing reference image in {clip.name}")
    finally:
        capture.release()
    x0, y0, x1, y1 = WORKSPACE
    openings = locate_cup_openings(frame[y0:y1, x0:x1])
    for opening in openings:
        x, y = opening["center_px"]
        opening["center_px"] = [x + x0, y + y0]
    return openings


def make_event(branch, opening, decision_time, entry_frame, click):
    return {"branch": branch, "decision_time": decision_time, "candidate_frame": entry_frame,
            "opening_id": opening["cup_id"], "cup_center_px": opening["center_px"],
            "review_click_inside_opening": opening_distance(click, opening) <= 1 if click is not None else None}


def retained_confirmation(clip, model):
    windows = measure_clip(clip, include_windows=True)["windows"]
    scored = [score_window(w, model) for w in windows]
    return min((w for w in scored if w["score"] >= model["threshold"] and w["recent_approach"] is not None),
               key=lambda w: (w["decision_frame"], w["start_frame"], w["cup_id"]), default=None)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--all-cached", action="store_true", help="Include provisional witness labels and the crossing guard")
    args = parser.parse_args()
    folder, manifest = read_session("tonight")
    verify_freeze(manifest)
    root = folder / "development_diagnostics"
    brief = json.loads((root / "reviewed_three/per_cup_comparison.json").read_text())
    retained = json.loads((root / "causal_retention_recent_approach.json").read_text())
    trials = {t["trial_id"]: t for t in manifest["trials"] if t["subset"] == "development"}
    retained_by_id = {r["trial_id"]: r for r in retained["trials"] if r["trial_id"] in trials}
    if args.all_cached:
        model_path = root / "retention_fit_v1/model.json"
        model = json.loads(model_path.read_text())
        snapshot = json.loads((root / "retention_fit_v1/setup_B_predictions.json").read_text())
        if hashlib.sha256(model_path.read_bytes()).hexdigest() != snapshot["model_sha256"]:
            raise ValueError("Retention model differs from the replayed model")
        scan = json.loads((root / "crossing_conflict_replay.json").read_text())
        crossings = {r["trial_id"]: r["crossings"] for r in scan["trials"]}
    rows = []
    for record in brief["trials"]:
        trial_id = record["trial_id"]
        if trial_id not in retained_by_id and not args.all_cached:
            continue
        clip = folder / "clips" / trials[trial_id]["clip_id"]
        if trial_id in retained_by_id:
            retained_decision = retained_by_id[trial_id]["decisions"]["first_recent_approach_window"]
        else:
            retained_decision = retained_confirmation(clip, model)
        reviewed = (clip / "ground_truth.json").exists()
        truth = json.loads((clip / ("ground_truth.json" if reviewed else "witness_note.json")).read_text())
        click = truth.get("receiving_cup_center_px")
        with (clip / "frame_times.csv").open() as file:
            times = [float(r["seconds_since_recording_start"]) for r in csv.DictReader(file)]
        brief_decision = next((e for e in record["per_cup_events"] if e["result"] == "make"), None)
        brief_event = retained_event = None
        if brief_decision:
            predictions = json.loads((root / "first_pass" / trial_id / "predictions.json").read_text())
            opening = next(o for o in predictions["openings"] if o["cup_id"] == brief_decision["cup_id"])
            brief_event = make_event("brief_entry", opening, brief_decision["timestamp"], brief_decision["entry_frame"], click)
        if retained_decision:
            opening = next(o for o in retained_openings(clip) if o["cup_id"] == retained_decision["cup_id"])
            retained_event = make_event("retention", opening, times[retained_decision["decision_frame"]],
                                        retained_decision["start_frame"], click)
        combined = first_confirmation(brief_event, retained_event)
        conflict = conflicting_crossing(combined, crossings[trial_id], record["per_cup_events"]) if args.all_cached else None
        mark = truth.get("event_frame")
        rows.append({"trial_id": trial_id, "truth": truth, "label_source": "human_review" if reviewed else "witness_note",
                     "brief": brief_event, "retained": retained_event, "combined": combined,
                     "guarded": None if conflict else combined, "conflict": conflict,
                     "video_latency_seconds": combined["decision_time"] - times[mark]
                     if combined and mark is not None else None})
        print(trial_id, truth["outcome"], "brief", brief_event is not None, "retained", retained_event is not None,
              "guarded", combined is not None and conflict is None, flush=True)
    makes = [r for r in rows if r["truth"]["outcome"] in ("make", "bounce_out")]
    summary = {"clips": len(rows), "reviewed_entries": len(makes),
               "correct_cup_confirmations": sum(bool(r["combined"] and r["combined"]["review_click_inside_opening"]) for r in makes),
               "false_makes": sum(r["combined"] is not None for r in rows if r["truth"]["outcome"] in ("miss", "no_throw"))}
    output = "combined_entry_first_confirmation.json"
    if args.all_cached:
        negatives = [r for r in rows if r["truth"]["outcome"] in ("miss", "no_throw")]
        summary = {"reviewed_clips": sum(r["label_source"] == "human_review" for r in rows),
                   "witness_only_clips": sum(r["label_source"] == "witness_note" for r in rows),
                   "entries": len(makes), "nonentries": len(negatives),
                   "arms": {arm: {"confirmed": sum(r[arm] is not None for r in makes),
                                   "false_makes": sum(r[arm] is not None for r in negatives),
                                   "reviewed_correct_cups": sum(bool(r[arm] and r[arm]["review_click_inside_opening"]) for r in makes)}
                            for arm in ("brief", "retained", "combined", "guarded")}}
        output = "combined_entry_development_replay.json"
    atomic_json(root / output, {
        "scope": "Cached development clips. Witness labels are provisional. Earliest confirmation latches; cup comparison uses image coordinates. No new fitting or B evaluation.",
        "summary": summary, "trials": rows})
    print(summary)


if __name__ == "__main__":
    main()
