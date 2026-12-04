"""Compare clip-wide selection with decisions emitted as windows mature."""

import csv
import hashlib
import json
import math
from concurrent.futures import ProcessPoolExecutor
from itertools import repeat

import cv2
import numpy as np

from ball_classifier import predict_probabilities
from cup_geometry import locate_cup_openings
from field_test import atomic_json, read_session, verify_freeze
from train_retained_entry import SHOT_HISTORY_SECONDS, WORKSPACE, measure_clip

MIN_APPROACH_OBSERVATIONS = 4
MIN_TRAVEL_RADII = 2.0
MIN_STRAIGHTNESS = .8


def passes_approach(evidence):
    return (evidence["started_outside"] and evidence["ended_closer"] and evidence["observations"] >= MIN_APPROACH_OBSERVATIONS
            and evidence["net_rim_radii"] >= MIN_TRAVEL_RADII
            and evidence["straightness"] >= MIN_STRAIGHTNESS)


def score_window(window, model):
    standardized = (np.asarray(window["features"]) - model["mean"]) / model["std"]
    score = float(predict_probabilities(standardized, np.asarray(model["weights"]), model["bias"]))
    recent = next((e for e in reversed(window["recent_approaches"]) if passes_approach(e)), None)
    return {**{k: v for k, v in window.items() if k != "recent_approaches"}, "score": score,
            "passes_approach": passes_approach(window["approach"]), "recent_approach": recent}


def evaluate_clip(clip, model, previous):
    measured = measure_clip(clip, include_windows=True)
    original_window = measured["selected"]
    if original_window is not None:
        original_window = {key: value for key, value in original_window.items() if key not in ("approach", "recent_approaches")}
    if original_window != previous["selected"]:
        raise ValueError(f"Archived candidate mismatch for {clip.name}")
    scored = [score_window(w, model) for w in measured["windows"]]
    accepted = sorted((w for w in scored if w["score"] >= model["threshold"]),
                      key=lambda w: (w["decision_frame"], w["start_frame"], w["cup_id"]))
    original = measured["selected"]
    original = score_window(original, model) if original is not None else None
    decisions = {
        "offline_best": original if original and original["score"] >= model["threshold"] else None,
        "first_window": accepted[0] if accepted else None,
        "first_approach_window": next((w for w in accepted if w["passes_approach"]), None),
        "first_recent_approach_window": next((w for w in accepted if w["recent_approach"] is not None), None),
    }
    # Outcomes are read after selecting a decision in each arm.
    truth = json.loads((clip / "ground_truth.json").read_text())
    with (clip / "frame_times.csv").open() as file:
        times = [float(r["seconds_since_recording_start"]) for r in csv.DictReader(file)]
    point = truth["receiving_cup_center_px"]
    target_id = None
    if point is not None:
        cap = cv2.VideoCapture(str(clip / "video.avi"))
        try:
            ok, raw = cap.read()
            if not ok:
                raise ValueError(f"Missing reference frame: {clip.name}")
        finally:
            cap.release()
        x0, y0, x1, y1 = WORKSPACE
        openings = locate_cup_openings(raw[y0:y1, x0:x1])
        nearest = min(openings, key=lambda o: math.dist((o["center_px"][0]+x0, o["center_px"][1]+y0), point), default=None)
        target_id = nearest["cup_id"] if nearest else None
    for event in decisions.values():
        if event is not None:
            event["cup_matches"] = event["cup_id"] == target_id if target_id is not None else None
            mark = truth["event_frame"]
            event["window_end_after_mark_seconds"] = times[event["decision_frame"]] - times[mark] if mark is not None else None
    return {"outcome": truth["outcome"], "target_cup": target_id, "event_frame": truth["event_frame"],
            "decisions": decisions, "windows": scored}


def summarize(rows, arm):
    makes = [r for r in rows if r["outcome"] == "make"]
    negatives = [r for r in rows if r["outcome"] in ("miss", "no_throw")]
    return {"makes": len(makes), "confirmed": sum(r["decisions"][arm] is not None for r in makes),
            "correct_cups": sum(bool(r["decisions"][arm] and r["decisions"][arm]["cup_matches"]) for r in makes),
            "nonentries": len(negatives), "false_makes": sum(r["decisions"][arm] is not None for r in negatives),
            "excluded_other_outcomes": len(rows)-len(makes)-len(negatives)}


def main():
    session, manifest = read_session("tonight")
    verify_freeze(manifest)
    root = session / "development_diagnostics/retention_fit_v1"
    model_path = root / "model.json"
    model = json.loads(model_path.read_text())
    prior = json.loads((root / "report.json").read_text())
    b = json.loads((root / "setup_B_predictions.json").read_text())
    assert hashlib.sha256(model_path.read_bytes()).hexdigest() == b["model_sha256"]
    assert hashlib.sha256((root / "frozen_train_retained_entry.py").read_bytes()).hexdigest() == b["extractor_sha256"]
    trials = []
    for group, predictions in (("reviewed_fit", prior["fit"]), ("validation", prior["validation"]),
                               ("B_regression", b["predictions"])):
        for prediction in predictions:
            clip = session / "clips" / prediction["clip_id"]
            if (clip / "ground_truth.json").exists():
                trials.append((group, prediction, clip))
    assert sum(group == "validation" for group, _, _ in trials) == len(prior["validation"])
    assert sum(group == "B_regression" for group, _, _ in trials) == len(b["predictions"])
    rows = []
    with ProcessPoolExecutor(max_workers=3) as pool:
        results = pool.map(evaluate_clip, (c for _, _, c in trials), repeat(model), (p for _, p, _ in trials))
        for (group, prediction, _), result in zip(trials, results, strict=True):
            rows.append({"group": group, "trial_id": prediction["trial_id"], **result})
            print(group, prediction["trial_id"], result["outcome"],
                  {arm: (event["cup_id"], event["decision_frame"]) if event else None
                   for arm, event in result["decisions"].items()}, flush=True)
    summary = {g: {arm: summarize([r for r in rows if r["group"] == g], arm) for arm in rows[0]["decisions"]}
               for g in ("reviewed_fit", "validation", "B_regression")}
    output = session / "development_diagnostics/causal_retention_recent_approach.json"
    atomic_json(output, {"scope": "Offline simulation of chronological window decisions. Model weights and score threshold fixed. B is an inspected regression set. Approach evidence is a 2D proxy for free flight. Timing excludes compute.",
                "approach_requirements": {"observations": MIN_APPROACH_OBSERVATIONS, "net_rim_radii": MIN_TRAVEL_RADII,
                    "straightness": MIN_STRAIGHTNESS, "history_seconds": SHOT_HISTORY_SECONDS}, "summary": summary, "trials": rows})
    print(json.dumps(summary), flush=True)


if __name__ == "__main__":
    main()
