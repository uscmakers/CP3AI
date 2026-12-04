"""Fit a candidate classifier and validate on separate development clips.

Candidate labels are derived from human point annotations: centers within 10 px
are positive; distant non-overlapping regions are negative. Intermediate cases
are excluded. These are approximate candidate labels, not hand-drawn masks.
"""

import argparse
import json
import random
from collections import defaultdict
from pathlib import Path

import cv2
import numpy as np

from appearance_classifier import FEATURE_NAMES, appearance_features, propose_regions
from ball_classifier import standardize, predict_probabilities, binary_cross_entropy
from motion_candidates import prepare_frame

ROOT = Path(__file__).resolve().parent / "data" / "video_dataset"


def load_annotations(dense=False):
    annotations = json.loads((ROOT / "ball_annotations.json").read_text())
    if not dense:
        return annotations
    model = json.loads((ROOT / "appearance_model/model.json").read_text())
    extra = json.loads((ROOT / "dense_ball_annotations.json").read_text())
    manifest = json.loads((ROOT / "dense_frames.json").read_text())
    if len({row["id"] for row in extra}) != len(extra):
        raise ValueError("Duplicate dense labels")
    if {row["id"] for row in extra} != {row["id"] for row in manifest}:
        raise ValueError("Dense labeling batch is incomplete or has unexpected records")
    if any(row["clip_id"] not in model["fit_clips"] for row in extra):
        raise ValueError("Dense labels must belong to the frozen fitting partition")
    # Dense corrections win on overlap; neither source annotation file is changed.
    merged = {row["id"]: row for row in annotations}
    merged.update({row["id"]: row for row in extra})
    return list(merged.values())


def collect(dense=False):
    split = json.loads((ROOT / "split.json").read_text())
    annotations = load_annotations(dense)
    grouped = defaultdict(list)
    for a in annotations:
        if a["clip_id"] not in split["development"]:
            raise ValueError("Evaluation clip in training annotations")
        if a["status"] != "ambiguous":
            grouped[a["clip_id"]].append(a)
    samples = []
    coverage = []
    for clip_id, labels in sorted(grouped.items()):
        capture = cv2.VideoCapture(str(ROOT.parent / "recordings" / clip_id / "video.avi"))
        try:
            ok, initial = capture.read()
            if not ok:
                raise RuntimeError(clip_id)
            background = prepare_frame(initial)
            for a in labels:
                if a["frame_index"] == 0:
                    continue
                capture.set(cv2.CAP_PROP_POS_FRAMES, a["frame_index"] - 1)
                ok, previous = capture.read()
                ok2, current = capture.read()
                if not ok or not ok2:
                    raise RuntimeError(a["id"])
                previous, current = prepare_frame(previous), prepare_frame(current)
                candidates = propose_regions(current, previous, background)
                nearest = min((float(np.linalg.norm(np.array(c["center"]) - a["center_px"]))
                               for c in candidates), default=None) if a["status"] == "visible" else None
                coverage.append({"id": a["id"], "clip_id": clip_id, "status": a["status"],
                                 "candidate_count": len(candidates), "nearest_center_error_px": nearest})
                for candidate in candidates:
                    if a["status"] == "not_visible":
                        label = 0
                    else:
                        distance = np.linalg.norm(np.array(candidate["center"]) - a["center_px"])
                        x, y, width, height = candidate["bbox"]
                        px, py = a["center_px"]
                        overlaps = x - 5 <= px <= x + width + 5 and y - 5 <= py <= y + height + 5
                        if distance <= 10:
                            label = 1
                        elif distance >= 25 and not overlaps:
                            label = 0
                        else:
                            continue
                    samples.append({"clip_id": clip_id, "frame_id": a["id"], "label": label,
                                    "features": appearance_features(current, background, candidate).tolist()})
        finally:
            capture.release()
    return samples, split, coverage


def metrics(y, probabilities, threshold):
    predicted = probabilities >= threshold
    tp = int(np.sum(predicted & (y == 1)))
    fp = int(np.sum(predicted & (y == 0)))
    fn = int(np.sum(~predicted & (y == 1)))
    return {"tp": tp, "fp": fp, "fn": fn, "tn": int(np.sum(~predicted & (y == 0))),
            "precision": tp / max(tp + fp, 1), "recall": tp / max(tp + fn, 1)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dense", action="store_true", help="Add audited dense training labels")
    args = parser.parse_args()
    output = ROOT / ("appearance_model_dense" if args.dense else "appearance_model")
    output.mkdir(exist_ok=True)
    samples, split, coverage = collect(args.dense)
    grouped = defaultdict(list)
    for clip_id in split["development"]:
        outcome = json.loads((ROOT.parent / "recordings" / clip_id / "ground_truth.json").read_text())["outcome"]
        grouped[outcome].append(clip_id)
    rng = random.Random(461)
    validation = []
    for outcome, clips in sorted(grouped.items()):
        rng.shuffle(clips)
        if outcome in ("make", "miss"):
            validation.extend(clips[:3])
    fit_ids = sorted(set(split["development"]) - set(validation))
    if args.dense:
        frozen = json.loads((ROOT / "appearance_model/model.json").read_text())
        fit_ids, validation = frozen["fit_clips"], frozen["validation_clips"]
    if set(fit_ids) & set(validation) or (set(fit_ids) | set(validation)) != set(split["development"]):
        raise ValueError("Invalid clip-level fitting/validation partition")
    fitting = [r for r in samples if r["clip_id"] in fit_ids]
    checking = [r for r in samples if r["clip_id"] in validation]
    X = np.array([r["features"] for r in fitting]).T
    y = np.array([r["label"] for r in fitting])
    V = np.array([r["features"] for r in checking]).T
    vy = np.array([r["label"] for r in checking])
    if len(np.unique(y)) != 2 or len(np.unique(vy)) != 2:
        raise ValueError("Both partitions need positive and negative candidates")
    S, mean, std = standardize(X)
    VS = (V - mean) / std
    # Balanced binary cross-entropy plus L2 regularization; bias is not penalized.
    balance = np.where(y == 1, len(y) / (2 * np.sum(y == 1)), len(y) / (2 * np.sum(y == 0)))
    weights = np.zeros(S.shape[0])
    bias = 0.0
    l2 = .01
    history = []
    for iteration in range(3000):
        probabilities = predict_probabilities(S, weights, bias)
        errors = (probabilities - y) * balance
        weights -= .05 * ((S @ errors) / len(y) + l2 * weights)
        bias -= .05 * np.mean(errors)
        if iteration % 100 == 0:
            history.append({"iteration": iteration,
                            "fit_unweighted_loss": float(binary_cross_entropy(y, predict_probabilities(S, weights, bias))),
                            "validation_loss": float(binary_cross_entropy(vy, predict_probabilities(VS, weights, bias)))})
    probabilities = predict_probabilities(VS, weights, bias)
    thresholds = [{"threshold": float(t), **metrics(vy, probabilities, t)} for t in np.arange(.2, .91, .1)]
    # Threshold is chosen on internal validation, never on the reserved evaluation clips.
    selected = max(thresholds, key=lambda r: (2 * r["precision"] * r["recall"] /
                   max(r["precision"] + r["recall"], 1e-9), r["precision"]))
    model = {"feature_names": FEATURE_NAMES, "weights": weights.tolist(), "bias": float(bias),
             "mean": mean[:, 0].tolist(), "std": std[:, 0].tolist(), "threshold": selected["threshold"],
             "fit_clips": fit_ids, "validation_clips": sorted(validation),
             "label_policy": "Within-10px positives; distant non-overlapping negatives; ambiguous candidates excluded",
             "limitations": "Small same-session dataset, predominantly green. Candidate-level validation excludes "
                             "balls with no candidate. Scores are not calibrated probabilities of shot success."}
    model["training_annotations"] = ["ball_annotations.json"] + (["dense_ball_annotations.json"] if args.dense else [])
    (output / "model.json").write_text(json.dumps(model, indent=2))
    report = {"fit_candidates": len(fitting), "fit_positives": int(y.sum()),
              "validation_candidates": len(checking), "validation_positives": int(vy.sum()),
              "thresholds": thresholds, "selected": selected, "history": history}
    baseline = json.loads((ROOT / "appearance_model/model.json").read_text()) if args.dense else None
    if baseline is not None:
        baseline_probabilities = predict_probabilities(
            (V - np.asarray(baseline["mean"])[:, None]) / np.asarray(baseline["std"])[:, None],
            np.asarray(baseline["weights"]), baseline["bias"])
        report["paired_original_candidate_metrics"] = metrics(vy, baseline_probabilities, baseline["threshold"])
    report["candidate_coverage"] = {}
    for name, clip_ids in (("fit", fit_ids), ("validation", validation)):
        visible = [r for r in coverage if r["clip_id"] in clip_ids and r["status"] == "visible"]
        report["candidate_coverage"][name] = {
            "visible_labels": len(visible),
            "with_proposal_within_10px": sum(r["nearest_center_error_px"] is not None and
                                              r["nearest_center_error_px"] <= 10 for r in visible),
            "without_any_proposal": sum(r["candidate_count"] == 0 for r in visible)}
    (output / "training_report.json").write_text(json.dumps(report, indent=2))
    (output / "candidate_examples.json").write_text(json.dumps(samples, indent=2))
    (output / "proposal_coverage.json").write_text(json.dumps(coverage, indent=2))
    print(json.dumps({k: v for k, v in report.items() if k not in ("history", "thresholds")}, indent=2))


if __name__ == "__main__":
    main()
