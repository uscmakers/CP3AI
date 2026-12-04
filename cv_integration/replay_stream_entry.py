"""One-pass, frame-ordered replay of the experimental green-ball score detector."""

import argparse
import csv
import hashlib
import json
import time
from collections import deque
from concurrent.futures import ProcessPoolExecutor, as_completed
from pathlib import Path
from unittest.mock import patch

import cv2
import numpy as np

import cup_entry_rule
from appearance_classifier import appearance_features, propose_regions
from benchmark_causal_retention import passes_approach
from benchmark_combined_entry import first_confirmation
from benchmark_crossing_conflict import conflicting_crossing, unresolved_crossings
from benchmark_cup_wall_entry import CupWallEntryRule, swept_crossing
from context_candidate_selector import ContextScorer, framewise_selection
from cup_context_features import cache_context_features
from cup_geometry import locate_cup_openings, opening_distance
from cup_reference_cache import CupReferenceCache
from field_test import HERE, MODEL_FILES, atomic_json, read_session, verify_freeze
from fast_stream_ops import FastCupReferenceCache, fast_ball_regions, regions_in_view
from local_segmentation import segment_local_candidates
from local_ball_search import LocalBallSearch
from motion_candidates import prepare_frame
from rack_ids import assign_rack_ids
from shot_outcome_evidence import ShotOutcomeEvidence
from train_retained_entry import (BALL_VIEW, FEATURES, WINDOW_SECONDS, WORKSPACE, green_point,
                                  recent_approaches, retention_features)
from visible_ball_extent import green_extent, rim_contexts
from unified_ball_observer import UnifiedBallObserver, proposal_extent

_USE_MEASUREMENT = object()


def crop(frame, box):
    x0, y0, x1, y1 = box
    if not 0 <= x0 < x1 <= frame.shape[1] or not 0 <= y0 < y1 <= frame.shape[0]:
        raise ValueError("Configured region is outside the image")
    return frame[y0:y1, x0:x1]


def event(branch, opening, candidate_frame, decision_time):
    return {"branch": branch, "opening_id": opening["cup_id"], "cup_center_px": opening["center_px"],
            "candidate_frame": candidate_frame, "decision_time": decision_time}


class RetentionStream:
    """Each window is evaluated once, at the first frame after it matures."""

    def __init__(self, openings, model):
        if model["features"] != FEATURES:
            raise ValueError("Unexpected retention feature order")
        self.openings = openings
        self.model = model
        self.times, self.points, self.speeds = [], [], []
        self.frame_indices = []
        self.approach_points = []
        self.last_seen = None
        self.inside = {o["cup_id"]: [] for o in openings}
        self.pending = {}

    def update(self, point, timestamp, camera_stable, frame_index=None, approach_point=_USE_MEASUREMENT):
        i = len(self.times)
        self.frame_indices.append(i if frame_index is None else frame_index)
        if approach_point is _USE_MEASUREMENT:
            approach_point = point
        self.approach_points.append(approach_point if approach_point is not None else (np.nan, np.nan))
        self.times.append(timestamp)
        self.points.append(point if point is not None else (np.nan, np.nan))
        speed = np.nan
        if point is not None:
            if self.last_seen is not None:
                j = self.last_seen
                delta = timestamp - self.times[j]
                if delta <= .06:
                    speed = np.linalg.norm(point - self.points[j]) / delta
            self.last_seen = i
        self.speeds.append(speed)
        candidates = []
        for opening in self.openings:
            key = opening["cup_id"]
            inside = self.inside[key]
            entered = point is not None and opening_distance(point, opening) <= 1
            crossing = entered and not (inside and inside[-1])
            inside.append(entered)
            radius = float(np.sqrt(np.prod(opening["axes_px"])) / 2)
            if key in self.pending:
                start, approach = self.pending[key]
                if timestamp >= self.times[start] + WINDOW_SECONDS:
                    del self.pending[key]
                    if approach and camera_stable:
                        x = retention_features(np.asarray(self.times), np.asarray(self.speeds), np.asarray(inside), start, i, radius)
                        z = (np.asarray(x) - self.model["mean"]) / self.model["std"]
                        logit = float(z @ self.model["weights"] + self.model["bias"])
                        score = float(1 / (1 + np.exp(-np.clip(logit, -60, 60))))
                        if score >= self.model["threshold"]:
                            candidates.append({**event("retention", opening, self.frame_indices[start], timestamp), "score": score})
            if crossing and key not in self.pending and camera_stable:
                points = np.asarray(self.approach_points)
                histories = recent_approaches(points, np.asarray(self.times), np.isfinite(points).all(axis=1), i, opening, radius)
                self.pending[key] = (i, any(passes_approach(h) for h in histories))
        return min(candidates, key=lambda r: (r["candidate_frame"], r["opening_id"]), default=None)


class ShotStream:
    def __init__(self, reference, timestamp, scorer, model, workspace, ball_view, fast=False, proposal_view=None,
                 appearance_approach=False, camera_check_scale=1., local_search=False, cup_min_value=170,
                 ball_observer_model=None, experimental_outcomes=False, rack_corners=None):
        if proposal_view is not None:
            crop(reference, proposal_view)
        self.proposal_view = proposal_view
        self.appearance_approach = appearance_approach
        self.local_search = LocalBallSearch() if local_search else None
        self.search_counts = {"local_frames": 0, "fallback_frames": 0, "broad_frames": 0}
        self.openings = locate_cup_openings(crop(reference, workspace), min_value=cup_min_value)
        for o in self.openings:
            x, y = o["center_px"]
            o["center_px"] = [x + workspace[0], y + workspace[1]]
        self.rack_corners = rack_corners
        if rack_corners is not None:
            self.openings = assign_rack_ids(self.openings, rack_corners)
        self.scorer = scorer
        self.background = self.previous = prepare_frame(reference)
        self.ball_observer = UnifiedBallObserver(ball_observer_model, self.background,
                            proposal_view or ball_view) if ball_observer_model is not None else None
        if self.ball_observer is not None:
            self.ball_observer.openings = self.openings
        self.outcome_evidence = (ShotOutcomeEvidence(reference.shape, self.openings)
                                 if experimental_outcomes and self.ball_observer and self.openings else None)
        cache_type = FastCupReferenceCache if fast else CupReferenceCache
        self.cache_options = {"camera_check_scale": camera_check_scale} if fast else {}
        self.cache = cache_type(reference, timestamp, self.openings, **self.cache_options) if self.openings else None
        self.fast = fast
        self.brief = CupWallEntryRule(self.openings) if self.openings else None
        self.retention = RetentionStream(self.openings, model)
        self.ball_view = ball_view
        self.color_reference = crop(reference, ball_view).copy()
        self.observed = deque(maxlen=3)
        self.crossings, self.brief_events = [], []
        self.decision = None
        self.completed_decisions = []
        self.last_diagnostics = None

    def refresh_rack(self, reference, timestamp, openings):
        """Replace the cup geometry and its reference together during downtime."""
        cache = type(self.cache)(reference, timestamp, openings, **self.cache_options)
        self.openings = openings
        self.cache = cache
        self.background = self.previous = cache.reference
        self.color_reference = crop(reference, self.ball_view).copy()
        self.brief = CupWallEntryRule(openings)
        if self.ball_observer is not None:
            self.ball_observer.openings = openings
            self.ball_observer.background = self.background
        if self.outcome_evidence is not None:
            self.outcome_evidence = ShotOutcomeEvidence(reference.shape, openings)
        self.reset_shot()

    def reset_shot(self):
        """Clear shot evidence after the caller has established a new-shot boundary.

        This does not detect when to rearm or refresh the cup/background references.
        """
        if self.decision is not None:
            self.completed_decisions.append(self.decision)
        if self.brief is not None:
            self.brief.reset_shot()
        self.retention = RetentionStream(self.openings, self.retention.model)
        self.observed.clear()
        self.crossings.clear()
        self.brief_events.clear()
        self.decision = None
        self.last_diagnostics = None
        if self.local_search is not None:
            self.local_search.reset()
        if self.ball_observer is not None:
            self.ball_observer.reset()
        if self.outcome_evidence is not None:
            self.outcome_evidence.reset()

    def update(self, frame, timestamp, index):
        if self.decision is not None or self.cache is None:
            return None
        current = prepare_frame(frame)
        # The initial rack region supplies the reference. Camera translation is checked on the full image.
        context = self.cache.observe(frame, timestamp, idle=False)
        stable = context["geometry_state"] != "stale_suspected"
        valid = {c["cup_id"]: stable and not c["persistent_rim_change"] for c in context["cups"]}
        geometry_state = "consistent" if all(valid.values()) else "needs_verification" if stable else "stale_suspected"
        def select(search_box):
            proposals = []
            if index:
                proposals = (fast_ball_regions(current, self.previous, self.background, search_box) if self.fast else
                             segment_local_candidates(current, self.background,
                                 regions_in_view(propose_regions(current, self.previous, self.background), search_box)))
            candidates = []
            for proposal in proposals:
                features = appearance_features(current, self.background, proposal)
                cup_context = cache_context_features(current, proposal, self.cache, {**context, "geometry_state": geometry_state})
                candidates.append({"center": proposal["center"], **self.scorer.score(features, cup_context)})
            return framewise_selection(candidates)["center"]

        bounds = self.proposal_view or (0, 0, frame.shape[1], frame.shape[0])
        search_box = self.local_search.search_box(timestamp, bounds) if self.local_search is not None and stable else None
        ball_result = self.ball_observer.update(current,self.previous,timestamp) if self.ball_observer else None
        point = ball_result['center'] if ball_result is not None else select(search_box if search_box is not None else self.proposal_view)
        fallback = search_box is not None and point is None
        self.search_counts["local_frames" if search_box is not None else "broad_frames"] += 1
        if fallback and self.ball_observer is None:
            self.search_counts["fallback_frames"] += 1
            point = select(self.proposal_view)
        if self.local_search is not None:
            self.local_search.observe(point, timestamp)
        self.previous = current
        observation = None
        seated_recovery = ball_result is not None and ball_result["search"] == "seated_recovery"
        # The small color mask measures presence. Its area is not comparable to a full proposal.
        if point is not None and not seated_recovery:
            extent, mask = proposal_extent(frame,ball_result['proposal']) if ball_result is not None else green_extent(frame, point)
            extent["rim_context_by_cup"] = rim_contexts(mask, self.openings)
            observation = {"observed": True, "center": point, "frame_index": index, "extent": extent}
            supported = extent["status"] == "measured" and extent["nearby_component_count"] == 1 and not extent["touches_frame_border"]
            self.observed.append({"frame_index": index, "timestamp": timestamp, "center": point,
                                  "geometry_state": geometry_state, "mask": mask if supported else None})
            if len(self.observed) == 3:
                self.crossings.extend(unresolved_crossings(*self.observed, self.openings, self.brief.settings, lambda p: p["mask"]))
        result = self.brief.update(timestamp, observation, valid)
        self.brief_events.extend(result["events"])
        brief = next((e for e in result["events"] if e["result"] == "make"), None)
        if brief:
            opening = next(o for o in self.openings if o["cup_id"] == brief["cup_id"])
            brief = {**event("brief_entry", opening, brief["entry_frame"], timestamp), "reason": brief["reason"]}
        green = np.asarray(point) if point is not None else None
        if self.ball_observer is None:
            green = green_point(crop(frame, self.ball_view), self.color_reference, self.ball_view[:2])
        approach = point if self.appearance_approach else green
        retained = self.retention.update(green, timestamp, stable, index,
                                         approach_point=None if seated_recovery else approach)
        self.last_diagnostics = {"green_point": green.tolist() if green is not None else None,
                                 "appearance_point": list(point) if point is not None else None,
                                 "geometry_state": geometry_state, "local_search_box": search_box,
                                 "broad_search_fallback": fallback}
        if ball_result is not None:
            self.last_diagnostics.update({'ball_source':'unified_multicolor','search':ball_result['search'],
                                         'predicted_only':ball_result['center'] is None and ball_result['predicted_center'] is not None})
        award = first_confirmation(brief, retained)
        if award:
            conflict = conflicting_crossing(award, self.crossings, self.brief_events)
            self.decision = {"result": "uncertain_competing_cup" if conflict else "make", "event": award,
                             "decision_frame": index, "conflict": conflict}
        elif self.outcome_evidence is not None:
            self.decision = self.outcome_evidence.update(
                current, self.background, timestamp, index, None if seated_recovery else point,
                self.ball_observer.history, self.ball_observer.color, valid, self.retention.pending,
                self.brief.state == "checking_entry")
        return self.decision


def run_clip(spec, model, models):
    cv2.setNumThreads(1)
    clip = Path(spec["path"])
    with (clip / "frame_times.csv").open() as file:
        times = [float(row["seconds_since_recording_start"]) for row in csv.DictReader(file)]
    if not times or not np.isfinite(times).all() or np.any(np.diff(times) <= 0):
        raise ValueError(f"Invalid frame timestamps: {clip.name}")
    cap = cv2.VideoCapture(str(clip / "video.avi"))
    detector = decision = None
    processing, decode = [], []
    try:
        with patch.object(cup_entry_rule, "far_side_crossing", swept_crossing):
            for i, timestamp in enumerate(times):
                start = time.perf_counter()
                ok, raw = cap.read()
                decoded = time.perf_counter()
                if not ok:
                    raise ValueError(f"Missing frame {i} in {clip.name}")
                if detector is None:
                    detector = ShotStream(raw, timestamp, ContextScorer(*models), model, spec["workspace"], spec["ball_view"],
                                          fast=spec.get("fast", False))
                decision = detector.update(raw, timestamp, i)
                processing.append(1000 * (time.perf_counter() - decoded))
                decode.append(1000 * (decoded - start))
                if decision:
                    break
    finally:
        cap.release()
    return {"trial_id": spec["trial_id"], "clip_id": clip.name, "decision": decision, "openings": detector.openings,
            "brief_events": detector.brief_events, "crossings": detector.crossings, "frames_processed": len(processing),
            "process_ms_mean": float(np.mean(processing)),
            "decode_and_process_ms_mean": float(np.mean(np.asarray(processing) + decode)),
            "process_ms_p50": float(np.percentile(processing, 50)), "process_ms_p95": float(np.percentile(processing, 95)),
            "decode_ms_p95": float(np.percentile(decode, 95)),
            "frame_period_ms_median": float(np.median(np.diff(times)) * 1000) if len(times) > 1 else None}


def score(prediction, spec):
    clip = Path(spec["path"])
    label_path = clip / "ground_truth.json"
    reviewed = label_path.exists()
    truth = json.loads((label_path if reviewed else clip / "witness_note.json").read_text())
    call = prediction["decision"]
    made = bool(call and call["result"] == "make")
    cup_match = None
    latency = None
    if made and truth.get("receiving_cup_center_px") is not None:
        opening = next(o for o in prediction["openings"] if o["cup_id"] == call["event"]["opening_id"])
        cup_match = opening_distance(truth["receiving_cup_center_px"], opening) <= 1
    if made and truth.get("event_frame") is not None:
        with (clip / "frame_times.csv").open() as file:
            times = [float(r["seconds_since_recording_start"]) for r in csv.DictReader(file)]
        latency = call["event"]["decision_time"] - times[truth["event_frame"]]
    return {**prediction, "truth_outcome": truth["outcome"], "label_source": "human_review" if reviewed else "witness_note",
            "cup_matches_review": cup_match, "video_latency_seconds": latency}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--trials", nargs="+")
    parser.add_argument("--reviewed", action="store_true")
    parser.add_argument("--reserved", action="store_true")
    parser.add_argument("--workers", type=int, default=3)
    parser.add_argument("--fast", action="store_true", help="Use the equivalent fast image operations")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if sum((args.trials is not None, args.reviewed, args.reserved)) != 1:
        parser.error("Choose --trials, --reviewed, or --reserved")
    folder, manifest = read_session("tonight")
    verify_freeze(manifest)
    model_path = folder / "development_diagnostics/retention_fit_v1/model.json"
    model = json.loads(model_path.read_text())
    models = [json.loads(p.read_text()) for p in MODEL_FILES]
    if args.reserved:
        split = json.loads((HERE / "data/video_dataset/split.json").read_text())
        # This region was chosen from the eight clear first frames before replaying shots.
        specs = [{"trial_id": k, "path": str(HERE / "data/recordings" / k), "workspace": (85, 15, 305, 245),
                  "ball_view": (0, 0, 640, 480)} for k in split["evaluation"]]
    else:
        specs = []
        for t in manifest["trials"]:
            if not t["clip_id"]:
                continue
            clip = folder / "clips" / t["clip_id"]
            if ((args.trials and t["trial_id"] not in args.trials)
                    or (args.reviewed and not (clip / "ground_truth.json").exists())):
                continue
            if t["actual_color"] == "green" or t["actual_color"] == t["planned_color"] == "unknown":
                specs.append({"trial_id": t["trial_id"], "path": str(clip), "workspace": WORKSPACE, "ball_view": BALL_VIEW})
        if args.trials and set(args.trials) != {s["trial_id"] for s in specs}:
            parser.error("Some requested trials are missing or use unsupported colors")
    if not specs:
        parser.error("No eligible recordings selected")
    for spec in specs:
        spec["fast"] = args.fast
    args.output.mkdir(parents=True, exist_ok=False)
    atomic_json(args.output / "configuration.json", {
        "specs": specs, "workers": args.workers, "reserved": args.reserved,
        "sha256": {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted(HERE.glob("*.py")) + [model_path] + MODEL_FILES}})
    predictions = {}
    errors = {}
    with ProcessPoolExecutor(max_workers=args.workers) as pool:
        jobs = {pool.submit(run_clip, spec, model, models): spec["trial_id"] for spec in specs}
        for job in as_completed(jobs):
            trial_id = jobs[job]
            try:
                prediction = job.result()
            except Exception as error:
                errors[trial_id] = repr(error)
                print(trial_id, "error", repr(error), flush=True)
                continue
            predictions[trial_id] = prediction
            atomic_json(args.output / (trial_id + ".json"), prediction)
            decision = prediction["decision"]
            print(trial_id, decision["result"] if decision else "no_confirmation", flush=True)
    if errors:
        atomic_json(args.output / "errors.json", errors)
        raise SystemExit("Replay incomplete. See errors.json and per-clip predictions.")
    # All predictions have been saved before outcomes enter evaluation.
    rows = [score(predictions[spec["trial_id"]], spec) for spec in specs]
    pos = [r for r in rows if r["truth_outcome"] in ("make", "bounce_out")]
    neg = [r for r in rows if r["truth_outcome"] in ("miss", "no_throw")]
    def called(row):
        return bool(row["decision"] and row["decision"]["result"] == "make")
    summary = {"clips": len(rows), "entries": len(pos), "entry_calls": sum(map(called, pos)),
               "correct_cups": sum(r["cup_matches_review"] is True for r in pos), "wrong_cups": sum(r["cup_matches_review"] is False for r in pos),
               "nonentries": len(neg), "false_makes": sum(map(called, neg)),
               "median_clip_p95_processing_ms": float(np.median([r["process_ms_p95"] for r in rows]))}
    atomic_json(args.output / "report.json", {"summary": summary, "trials": rows,
                "scope": "Single-pass frame-ordered replay. Video latency excludes computation. Processing timings include scheduling contention and exclude decode. Legacy holdout labels may require entry-policy review."})
    print(summary)


if __name__ == "__main__":
    main()
