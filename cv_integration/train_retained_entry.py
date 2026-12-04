"""Fit an offline green-ball retention model on complete, separated clips."""

import argparse
import csv
import json
from concurrent.futures import ProcessPoolExecutor

import cv2
import numpy as np

from ball_classifier import binary_cross_entropy, predict_probabilities, standardize
from cup_geometry import locate_cup_openings, opening_distance
from field_test import atomic_json, read_session, verify_freeze

# Chosen before feature extraction or fitting. B remains the final evaluation.
VALIDATION = frozenset("A04 A05 A12 C02 C04 C12 D05 D07 D10 D12 E06 E12".split())
WORKSPACE = (210, 205, 495, 410)
BALL_VIEW = (175, 65, 640, 470)
WINDOW_SECONDS = .45
APPROACH_SECONDS = .12
SHOT_HISTORY_SECONDS = .30
FEATURES = ["log_approach_speed", "inside_fraction", "late_inside_fraction",
            "longest_inside_fraction", "log_inside_speed"]


def approach_evidence(points, times, observed, prior, start, opening, radius):
    indices = np.flatnonzero(observed[prior:start + 1]) + prior
    gaps = np.flatnonzero(np.diff(times[indices]) > .06)
    if len(gaps):
        indices = indices[gaps[-1] + 1:]
    path = points[indices]
    travel = float(np.linalg.norm(path[-1] - path[0]))
    path_length = float(np.linalg.norm(np.diff(path, axis=0), axis=1).sum())
    return {"observations": len(path), "net_rim_radii": travel / float(radius),
            "straightness": travel / path_length if path_length else 0.,
            "started_outside": opening_distance(path[0], opening) > 1,
            "ended_closer": opening_distance(path[-1], opening) < opening_distance(path[0], opening),
            "last_frame": int(start)}


def recent_approaches(points, times, observed, start, opening, radius):
    history_start = np.searchsorted(times, times[start] - SHOT_HISTORY_SECONDS)
    indices = np.flatnonzero(observed[history_start:start + 1]) + history_start
    gaps = np.flatnonzero(np.diff(times[indices]) > .06)
    if len(gaps):
        indices = indices[gaps[-1] + 1:]
    return [approach_evidence(points, times, observed,
                             max(indices[0], np.searchsorted(times, times[end] - APPROACH_SECONDS)),
                             end, opening, radius)
            for end in indices]


def green_point(view, reference, offset):
    green = cv2.inRange(cv2.cvtColor(view, cv2.COLOR_BGR2HSV), (35, 80, 50), (85, 255, 255))
    unchanged = cv2.inRange(cv2.absdiff(view, reference), (0, 0, 0), (25, 25, 25))
    mask = cv2.bitwise_and(green, cv2.bitwise_not(unchanged))
    count, _, stats, centers = cv2.connectedComponentsWithStats(mask)
    eligible = [j for j in range(1, count) if 12 <= stats[j, 4] <= 1800 and max(stats[j, 2:4]) <= 85]
    if not eligible:
        return None
    selected = max(eligible, key=lambda j: stats[j, 4])
    return centers[selected] + offset


def retention_features(times, speed, inside, start, end, radius):
    late = int(np.searchsorted(times, times[start] + .30))
    prior = int(np.searchsorted(times, times[start] - APPROACH_SECONDS))
    incoming = speed[prior:start + 1]
    interior_speed = speed[start:end][inside[start:end]]
    run = longest = 0
    for present in inside[start:end]:
        run = run + 1 if present else 0
        longest = max(longest, run)

    def log_speed(values):
        finite = values[np.isfinite(values)]
        return float(np.log1p(np.median(finite) / radius)) if len(finite) else 0.

    return [log_speed(incoming), float(np.mean(inside[start:end])),
            float(np.mean(inside[late:end])) if late < end else 0.,
            longest / (end - start), log_speed(interior_speed)]


def measure_clip(clip, include_windows=False):
    cv2.setNumThreads(1)
    with (clip / "frame_times.csv").open() as file:
        times = np.array([float(r["seconds_since_recording_start"]) for r in csv.DictReader(file)])
    if len(times) < 2 or not np.isfinite(times).all() or np.any(np.diff(times) <= 0):
        raise ValueError(f"Invalid capture timestamps: {clip.name}")
    cap = cv2.VideoCapture(str(clip / "video.avi"))
    x0, y0, x1, y1 = WORKSPACE
    points = np.full((len(times), 2), np.nan)
    try:
        for i in range(len(times)):
            ok, raw = cap.read()
            if not ok:
                raise ValueError(f"Missing frame {i}: {clip.name}")
            # Include approach outside the rack while excluding foreground furniture.
            bx0, by0, bx1, by1 = BALL_VIEW
            view = raw[by0:by1, bx0:bx1]
            if i == 0:
                openings = locate_cup_openings(raw[y0:y1, x0:x1])
                for opening in openings:
                    x, y = opening["center_px"]
                    opening["center_px"] = [x + x0, y + y0]
                reference = view.copy()
            point = green_point(view, reference, [bx0, by0])
            if point is not None:
                points[i] = point
        if cap.read()[0]:
            raise ValueError(f"More video frames than timestamps: {clip.name}")
    finally:
        cap.release()
    observed = np.isfinite(points).all(axis=1)
    speed = np.full(len(times), np.nan)
    previous = None
    for i in np.flatnonzero(observed):
        if previous is not None and times[i] - times[previous] <= .06:
            speed[i] = np.linalg.norm(points[i] - points[previous]) / (times[i] - times[previous])
        previous = i
    windows = []
    for opening in openings:
        inside = np.array([valid and opening_distance(point, opening) <= 1 for point, valid in zip(points, observed)])
        radius = np.sqrt(np.prod(opening["axes_px"])) / 2
        ready = 0
        for start in np.flatnonzero(inside & ~np.r_[False, inside[:-1]]):
            if start < ready or times[start] + WINDOW_SECONDS > times[-1]:
                continue
            end = int(np.searchsorted(times, times[start] + WINDOW_SECONDS))
            ready = end
            prior = int(np.searchsorted(times, times[start] - APPROACH_SECONDS))
            feature = retention_features(times, speed, inside, start, end, radius)
            window = {"cup_id": opening["cup_id"], "start_frame": int(start), "decision_frame": end,
                      "features": feature}
            if include_windows:
                window["approach"] = approach_evidence(points, times, observed, prior, start, opening, radius)
                window["recent_approaches"] = recent_approaches(points, times, observed, start, opening, radius)
            windows.append(window)
    # The same selection is used for fitting and validation and uses image evidence only.
    best = max(windows, key=lambda w: (w["features"][2], w["features"][1], w["features"][0]), default=None)
    result = {"openings": len(openings), "candidate_count": len(windows), "selected": best}
    if include_windows:
        result["windows"] = windows
    return result


def fit_model(rows):
    fit = [row for row in rows if row["selected"] is not None]
    y = np.array([r["retained"] for r in fit], dtype=float)
    if len(np.unique(y)) != 2:
        raise ValueError("Fitting candidates must include both classes")
    X = np.array([r["selected"]["features"] for r in fit]).T
    S, mean, std = standardize(X)
    balance = np.where(y == 1, len(y) / (2 * y.sum()), len(y) / (2 * (len(y) - y.sum())))
    weights = np.zeros(S.shape[0])
    bias = 0.
    initial_loss = binary_cross_entropy(y, predict_probabilities(S, weights, bias))
    for _ in range(1500):
        errors = (predict_probabilities(S, weights, bias) - y) * balance
        weights -= .05 * (S @ errors / len(y) + .1 * weights)
        bias -= .05 * np.mean(errors)
    return {"features": FEATURES, "weights": weights.tolist(), "bias": float(bias),
            "mean": mean[:, 0].tolist(), "std": std[:, 0].tolist(), "threshold": .5,
            "fit_candidates": [r["trial_id"] for r in fit],
            "fit_loss_before": float(initial_loss),
            "fit_loss_after": float(binary_cross_entropy(y, predict_probabilities(S, weights, bias)))}


def evaluate(rows, model):
    for row in rows:
        window = row["selected"]
        row["score"] = (float(predict_probabilities((np.asarray(window["features"]) - model["mean"]) / model["std"],
                                                   np.asarray(model["weights"]), model["bias"])) if window else None)
        row["predicted_retained"] = row["score"] is not None and row["score"] >= model["threshold"]
    return {"clips": len(rows), "retained": sum(r["retained"] for r in rows),
            "retained_confirmed": sum(r["retained"] and r["predicted_retained"] for r in rows),
            "nonentries": sum(not r["retained"] for r in rows),
            "false_makes": sum(not r["retained"] and r["predicted_retained"] for r in rows),
            "no_candidate": sum(r["selected"] is None for r in rows)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workers", type=int, default=3)
    args = parser.parse_args()
    folder, manifest = read_session("tonight")
    verify_freeze(manifest)
    output = folder / "development_diagnostics" / "retention_fit_v1"
    fit, validation = [], []
    for trial in manifest["trials"]:
        if trial["subset"] != "development" or trial.get("actual_color") != "green" or not trial["clip_id"]:
            continue
        clip = folder / "clips" / trial["clip_id"]
        reviewed = (clip / "ground_truth.json").exists()
        label = json.loads((clip / ("ground_truth.json" if reviewed else "witness_note.json")).read_text())
        if label["outcome"] not in ("make", "miss", "no_throw"):
            continue
        partition = validation if trial["trial_id"] in VALIDATION else fit
        partition.append({"trial_id": trial["trial_id"], "clip_id": trial["clip_id"], "retained": label["outcome"] == "make",
                          "outcome": label["outcome"], "label_source": "human_review" if reviewed else "witness_note"})
    if {r["trial_id"] for r in validation} != VALIDATION:
        raise ValueError("Validation partition changed or has an ineligible outcome")
    output.mkdir(parents=True, exist_ok=False)
    atomic_json(output / "split.json", {"fit": fit, "validation": validation,
                "reserved_evaluation": [t["trial_id"] for t in manifest["trials"] if t["subset"] == "evaluation"]})
    with ProcessPoolExecutor(max_workers=args.workers) as pool:
        clips = [folder / "clips" / r["clip_id"] for r in fit + validation]
        for row, features in zip(fit + validation, pool.map(measure_clip, clips), strict=True):
            row.update(features)
            print(row["trial_id"], row["openings"], row["candidate_count"], flush=True)
    model = fit_model(fit)
    summary = {"fit": evaluate(fit, model), "validation": evaluate(validation, model)}
    atomic_json(output / "model.json", model)
    atomic_json(output / "report.json", {"scope": "Experimental green-only retained-entry classification from provisional clip outcomes. Bounce-outs excluded from this branch. No model selection on validation and no B replay.",
                "workspace_xyxy": WORKSPACE, "window_seconds": WINDOW_SECONDS,
                "summary": summary, "fit": fit, "validation": validation})
    print(json.dumps(summary), flush=True)


if __name__ == "__main__":
    main()
