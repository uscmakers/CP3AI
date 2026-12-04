"""Experimental causal selection. Predictions are never observed detections.

Classifier weights and operating thresholds are frozen. Association parameters
are engineering assumptions, not learned/calibrated probabilities of a shot.
"""

import numpy as np

from appearance_classifier import FEATURE_NAMES
from cup_context_features import CONTEXT_NAMES
from trajectory_filter import TrajectoryFilter


def model_probability(model, features):
    values = (np.asarray(features) - np.asarray(model["mean"])) / np.asarray(model["std"])
    z = np.asarray(model["weights"]) @ values + model["bias"]
    return float(1 / (1 + np.exp(-np.clip(z, -60, 60))))


class ContextScorer:
    def __init__(self, appearance, context):
        if appearance["feature_names"] != FEATURE_NAMES or context["feature_names"] != FEATURE_NAMES + CONTEXT_NAMES:
            raise ValueError("Unexpected model feature order")
        if any(appearance[k] != context[k] for k in ("fit_clips", "validation_clips")):
            raise ValueError("Models must share frozen partitions")
        self.appearance = appearance
        self.context = context

    def score(self, features, context, mode="fallback"):
        if mode not in ("appearance", "context", "fallback"):
            raise ValueError("Unknown scoring mode")
        use_context = mode == "context" or (mode == "fallback" and context[0] == 1)
        model = self.context if use_context else self.appearance
        vector = list(features) + (list(context) if use_context else [])
        return {"probability": model_probability(model, vector),
                "threshold": model["threshold"],
                "scoring_model": "context" if use_context else "appearance"}


def framewise_selection(candidates):
    # Keep the previous framewise rule as the paired experimental control.
    selected = max(candidates, key=lambda c: c["probability"], default=None)
    if selected is None or selected["probability"] < selected["threshold"]:
        return {"status": "missing", "center": None, "predicted_center": None}
    return {"status": "observed", "center": list(selected["center"]),
            "predicted_center": None, "probability": selected["probability"]}


class TemporalCandidateSelector:
    def __init__(self, max_gap=.12, minimum_hits=2, continuation_floor=.1):
        self.max_gap = max_gap
        self.minimum_hits = minimum_hits
        self.continuation_floor = continuation_floor
        self.filter = None
        self.last_seen = None
        self.last_timestamp = None
        self.hits = 0
        self.identifier = -1

    def update(self, candidates, timestamp, diagnostics=False):
        if not np.isfinite(timestamp) or (self.last_timestamp is not None and timestamp <= self.last_timestamp):
            raise ValueError("Finite, increasing timestamps required")
        expired = False
        if self.filter is not None and timestamp - self.last_seen > self.max_gap:
            self.filter = None
            self.hits = 0
            expired = True
        acquiring = self.filter is None
        assessments = []
        prior_center = None
        selected = None
        if self.filter is None:
            if diagnostics:
                assessments = [{"center": list(c["center"]), "probability": c["probability"],
                                "threshold": c["threshold"],
                                "reason": "eligible" if c["probability"] >= c["threshold"] else "below_acquisition_threshold"}
                               for c in candidates]
            strong = [c for c in candidates if c["probability"] >= c["threshold"]]
            selected = max(strong, key=lambda c: c["probability"], default=None)
            if selected is not None:
                self.filter = TrajectoryFilter(selected["center"], np.asarray(selected["measurement_covariance"]))
                self.identifier += 1
                self.hits = 1
        else:
            self.filter.predict(timestamp - self.last_timestamp)
            prior_center = self.filter.position.tolist()
            ranked = []
            for candidate in candidates:
                p = candidate["probability"]
                strong = p >= candidate["threshold"]
                entry = {"center": list(candidate["center"]), "probability": p,
                         "threshold": candidate["threshold"]}
                if not strong and (self.hits < self.minimum_hits or p < self.continuation_floor):
                    if diagnostics:
                        assessments.append({**entry, "reason": "unconfirmed_weak" if self.hits < self.minimum_hits else "below_continuation_floor"})
                    continue
                covariance = np.asarray(candidate["measurement_covariance"])
                innovation = self.filter.innovation_distance(candidate["center"], covariance)
                distance = np.linalg.norm(np.asarray(candidate["center"]) - self.filter.position)
                # The covariance gate expands during gaps, but cannot grow
                # without bound and acquire unrelated distant objects.
                pixel_gate = min(75, 22 + 700 * (timestamp - self.last_seen))
                if diagnostics:
                    assessments.append({**entry, "innovation_squared": innovation, "distance_px": float(distance),
                                        "pixel_gate": pixel_gate,
                                        "reason": "innovation_gate" if innovation > 9 else "pixel_gate" if distance > pixel_gate else "eligible"})
                if innovation > 9 or distance > pixel_gate:
                    continue
                log_odds = np.log(np.clip(p, 1e-6, 1 - 1e-6) / np.clip(1 - p, 1e-6, 1))
                ranked.append((float(log_odds - .5 * innovation), candidate))
            selected = max(ranked, key=lambda item: item[0], default=(None, None))[1]
            if selected is not None:
                self.filter.correct(selected["center"], np.asarray(selected["measurement_covariance"]))
                self.hits += 1
        self.last_timestamp = timestamp
        if selected is not None:
            self.last_seen = timestamp
        confirmed = self.filter is not None and self.hits >= self.minimum_hits
        observed = selected is not None and confirmed
        result = {"status": "observed" if observed else "predicted_only" if confirmed else "missing",
                # Raw observed center avoids adding the previously measured
                # smoothing lag. Filtering is used for association only.
                "center": list(selected["center"]) if observed else None,
                "predicted_center": self.filter.position.tolist() if confirmed and not observed else None,
                "estimated_center": self.filter.position.tolist() if self.filter is not None else None,
                "position_covariance": self.filter.covariance[:2, :2].tolist() if self.filter is not None else None,
                "track_id": self.identifier if self.filter is not None else None,
                "probability": selected["probability"] if selected is not None else None}
        if diagnostics:
            result["diagnostics"] = {"stage": "acquisition" if acquiring else "association",
                                     "expired_previous_track": expired, "hits": self.hits,
                                     "prior_center": prior_center, "candidates": assessments,
                                     "selected_index": next((i for i, c in enumerate(candidates) if c is selected), None)}
        return result


class RecoveryCandidateSelector:
    """Strong framewise evidence wins; motion can only add weak observations.

    Weak continuations cannot keep themselves alive indefinitely: they require
    a confirmed track and a strong observation within max_gap seconds.
    """

    def __init__(self, max_gap=.12):
        self.tracker = TemporalCandidateSelector(max_gap=max_gap)
        self.last_strong = None

    def update(self, candidates, timestamp, diagnostics=False):
        if not np.isfinite(timestamp) or (self.tracker.last_timestamp is not None and timestamp <= self.tracker.last_timestamp):
            raise ValueError("Finite, increasing timestamps required")
        strong = [c for c in candidates if c["probability"] >= c["threshold"]]
        chosen = max(strong, key=lambda c: c["probability"], default=None)
        if chosen is not None:
            result = self.tracker.update([chosen], timestamp, diagnostics=diagnostics)
            reset = result["probability"] is None
            if reset:
                # The old trajectory may be wrong. Do not let it suppress the
                # same above-threshold observation the framewise control uses.
                self.tracker.filter = TrajectoryFilter(chosen["center"], np.asarray(chosen["measurement_covariance"]))
                self.tracker.identifier += 1
                self.tracker.hits = 1
                self.tracker.last_seen = timestamp
            self.last_strong = timestamp
            result.update({"status": "observed", "center": list(chosen["center"]),
                           "predicted_center": None, "probability": chosen["probability"],
                           "estimated_center": self.tracker.filter.position.tolist(),
                           "position_covariance": self.tracker.filter.covariance[:2, :2].tolist(),
                           "track_id": self.tracker.identifier,
                           "evidence": "strong_appearance", "trajectory_reset": reset})
            if diagnostics:
                result["diagnostics"]["hits"] = self.tracker.hits
                result["diagnostics"]["recovered_strong_observation"] = reset
            return result
        if self.last_strong is None or timestamp - self.last_strong > self.tracker.max_gap:
            self.tracker.filter = None
            self.tracker.hits = 0
        result = self.tracker.update(candidates, timestamp, diagnostics=diagnostics)
        result["evidence"] = "weak_motion_supported" if result["center"] is not None else "none"
        result["trajectory_reset"] = False
        return result
