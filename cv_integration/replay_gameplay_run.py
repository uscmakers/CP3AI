"""Replay all saved camera frames using recorded operator throw boundaries.

No live queue or frame-rate limit. Results are predictions, not human labels.
"""

import argparse
import csv
import json
import time
from pathlib import Path

import cv2
import numpy as np

from context_candidate_selector import ContextScorer
from continuous_gameplay import GameplayStream, save_make_events
from field_test import HERE, MODEL_FILES, atomic_json
from rack_ids import IdleRackScanner
from replay_stream_entry import ShotStream
from replay_latency import simulate_latency


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--camera-check-scale", type=float, choices=(1., .5), default=1.)
    parser.add_argument("--local-search", action="store_true")
    parser.add_argument("--ball-model", type=Path, help="Replay with an alternate observer model")
    parser.add_argument("--rack-corners", type=int, nargs=4, metavar=("X9", "Y9", "X0", "Y0"),
                        help="Use image coordinates for cup 9 and cup 0 to number the rack")
    parser.add_argument("--rack-rescan", action=argparse.BooleanOptionalAction,
                        help="Periodically rescan the rack while no throw is active")
    parser.add_argument("--experimental-outcomes", action=argparse.BooleanOptionalAction,
                        help="Test seated recovery and measured departures on recorded throws")
    args = parser.parse_args()
    config = json.loads((args.run / "configuration.json").read_text())
    experimental_outcomes = (config.get("experimental_outcomes", False)
                             if args.experimental_outcomes is None else args.experimental_outcomes)
    observer = json.loads(args.ball_model.read_text()) if args.ball_model else config.get("ball_model_snapshot")
    rack_corners = args.rack_corners if args.rack_corners is not None else config.get("rack_corners")
    rack_rescan = (config.get("rack_rescan", False) if args.rack_rescan is None else args.rack_rescan)
    if rack_rescan and rack_corners is None:
        parser.error("Rack rescanning requires the coordinates of cup 9 and cup 0")
    commands = json.loads((args.run / "events.json").read_text())["events"]
    with (args.run / "frame_times.csv").open() as file:
        times = [float(r["seconds_since_recording_start"]) for r in csv.DictReader(file)]
    if not times or any(b <= a for a, b in zip(times, times[1:])):
        raise ValueError("Recording timestamps must increase")
    args.output.mkdir(parents=True, exist_ok=False)
    cv2.setNumThreads(1)
    model = json.loads((HERE / "data/test_sessions/tonight/development_diagnostics/retention_fit_v1/model.json").read_text())
    scorer = ContextScorer(*[json.loads(p.read_text()) for p in MODEL_FILES])
    cap = cv2.VideoCapture(str(args.run / "video.avi"))
    game = None
    boundaries = []
    active_times = []
    decode_times = []
    frame_costs = []
    try:
        ok, first = cap.read()
        if not ok:
            raise ValueError("Cannot read recording")
        reference = cv2.imread(str(args.run / "reference.png"))
        if reference is None:
            raise ValueError("Missing original scene reference")
        view = config.get("ball_view", (0, 0, first.shape[1], first.shape[0]))
        detector = ShotStream(reference, 0., scorer, model, config["workspace"], view,
                              fast=True, proposal_view=config.get("proposal_view", view),
                              appearance_approach=True, camera_check_scale=args.camera_check_scale,
                              local_search=args.local_search, cup_min_value=config.get("cup_min_value", 170),
                              ball_observer_model=observer, experimental_outcomes=experimental_outcomes,
                              rack_corners=rack_corners)
        initial_openings = detector.openings
        rack_scanner = (IdleRackScanner(initial_openings, config["workspace"], config.get("cup_min_value", 170))
                        if rack_rescan else None)
        game = GameplayStream(detector, attempt_seconds=config.get('attempt_seconds'), rack_scanner=rack_scanner)
        previous = first
        command = 0
        for index, timestamp in enumerate(times[1:], 1):
            started = time.perf_counter()
            ok, frame = cap.read()
            decode_times.append(time.perf_counter() - started)
            if not ok:
                raise ValueError(f"Missing saved frame {index}")
            frame_started = time.perf_counter()
            while command < len(commands) and commands[command]["timestamp"] <= times[index - 1] + 1e-8:
                cue = commands[command]
                if cue["type"] == "throw_started":
                    if game.active:
                        # A previous live call can fail to reproduce after lossy video compression.
                        # Keep the new operator boundary without inventing that missing score.
                        boundaries.append({"throw_id": game.throw_id, "reason": "next_operator_throw"})
                        game.end_throw(times[index - 1])
                    game.begin_throw(previous, cue["timestamp"])
                elif cue["type"] == "no_confirmation":
                    game.end_throw(cue["timestamp"])
                command += 1
            active = game.active
            started = time.perf_counter()
            result = game.update(frame, timestamp, index)
            frame_costs.append({"frame": index, "timestamp": timestamp, "active": active,
                                "throw_id": game.throw_id,
                                "service_seconds": time.perf_counter() - frame_started + decode_times[-1],
                                "decision": bool(result)})
            if active:
                active_times.append(time.perf_counter() - started)
            if result:
                print(json.dumps(result), flush=True)
            previous = frame
            if index % 1500 == 0:
                print(f"Processed {index}/{len(times)} frames", flush=True)
        if cap.read()[0]:
            raise ValueError("Video contains more frames than the timing file")
        latency = []
        for overhead in (0., 2., 5.):
            simulation = simulate_latency([f["timestamp"] for f in frame_costs],
                                          [f["service_seconds"] for f in frame_costs], overhead)
            delays = simulation.pop("completion_delays")
            waits = simulation.pop("waits")
            simulation["throws"] = []
            for throw in sorted({f["throw_id"] for f in frame_costs if f["active"]}):
                indices = [i for i, f in enumerate(frame_costs) if f["active"] and f["throw_id"] == throw]
                decisions = [i for i in indices if frame_costs[i]["decision"]]
                simulation["throws"].append({"throw_id": throw,
                    "wait_at_first_active_frame_seconds": waits[indices[0]],
                    "max_completion_delay_seconds": max(delays[i] for i in indices),
                    "decision_extra_delay_seconds": delays[decisions[0]] if decisions else None})
            latency.append(simulation)
        with (args.output / "frame_service_times.csv").open("w") as file:
            writer = csv.DictWriter(file, fieldnames=list(frame_costs[0]))
            writer.writeheader()
            writer.writerows(frame_costs)
        save_make_events(args.output, game.events)
        atomic_json(args.output / "report.json", {
            "source": str(args.run.resolve()), "frames_processed": len(times),
            "events": game.events, "unfinished_throw": game.throw_id if game.active else None,
            "forced_boundaries": boundaries,
            "original_live_events": commands,
            "camera_check_scale": args.camera_check_scale,
            "observer_model_override": str(args.ball_model.resolve()) if args.ball_model else None,
            "experimental_outcomes": experimental_outcomes,
            "rack_corners": rack_corners,
            "rack_rescan": rack_rescan,
            "openings": initial_openings,
            "local_search": args.local_search,
            "search_counts": detector.search_counts,
            "latency_simulations": latency,
            "latency_scope": "FIFO simulation using recorded read-completion arrivals and measured replay decode, "
                             "operator-boundary handling and update costs. Excludes startup, capture, encoding, "
                             "GUI and log writes. 2/5 ms extra per frame are sensitivity assumptions only. "
                             "A decision delay is additional processing delay, not physical entry-to-result latency. "
                             "Operator boundaries use recorded frame times, not simulated UI responsiveness.",
            "timing": {"active_frames": len(active_times),
                       "active_mean_ms": float(np.mean(active_times) * 1000) if active_times else None,
                       "active_p95_ms": float(np.percentile(active_times, 95) * 1000) if active_times else None,
                       "decode_mean_ms": float(np.mean(decode_times) * 1000)},
            "scope": "All saved frames, including the live backlog. Predictions only; human outcomes are not inferred. "
                     "Saved MJPEG pixels can differ from the original uncompressed live frames."})
    finally:
        cap.release()


if __name__ == "__main__":
    main()
