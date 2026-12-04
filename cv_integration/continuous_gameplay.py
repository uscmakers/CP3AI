"""Continuous camera/replay harness with explicit, operator-supplied throw boundaries.

Press n before a throw, x to end an unconfirmed attempt, and q to save and quit.
No-confirmation is not a verified miss. Automatic throw detection is not implemented.
"""

import argparse
import csv
import json
import math
import sys
import time
from collections import deque
from pathlib import Path
from unittest.mock import patch

import cv2

import cup_entry_rule
from benchmark_cup_wall_entry import swept_crossing
from context_candidate_selector import ContextScorer
from field_test import HERE, MODEL_FILES, atomic_json
from frame_capture import FrameCapture, recent_fps
from motion_candidates import prepare_frame
from rack_ids import IdleRackScanner, select_rack_corners
from replay_stream_entry import ShotStream


class GameplayStream:
    """Publish a decision once per explicitly started throw; preserve the scene."""

    def __init__(self, detector, attempt_seconds=None, rack_scanner=None):
        if attempt_seconds is not None and (not math.isfinite(attempt_seconds) or attempt_seconds <= 0):
            raise ValueError('Attempt duration must be positive and finite')
        self.detector = detector
        self.rack_scanner = rack_scanner
        self.attempt_seconds = attempt_seconds
        self.attempt_started = None
        self.active = False
        self.throw_id = 0
        self.events = []
        self.last_timestamp = None
        self.last_index = None
        self.display_result = None
        self.frame_times = deque(maxlen=60)

    def begin_throw(self, frame, timestamp):
        if self.active:
            raise ValueError("End the active throw before starting another")
        if self.rack_scanner is not None:
            self.rack_scanner.clear_candidate()
        self.detector.reset_shot()
        # Avoid measuring motion across the pause or retrieval interval.
        self.detector.previous = prepare_frame(frame)
        self.throw_id += 1
        self.active = True
        self.attempt_started = timestamp
        self.display_result = None
        self.events.append({"type": "throw_started", "throw_id": self.throw_id,
                            "timestamp": timestamp})

    def end_throw(self, timestamp):
        if self.active:
            self.display_result = {"type": "no_confirmation", "throw_id": self.throw_id,
                                   "timestamp": timestamp}
            self.events.append(self.display_result)
            self.detector.reset_shot()
            self.active = False

    def update(self, frame, timestamp, index):
        if self.last_timestamp is not None and timestamp <= self.last_timestamp:
            raise ValueError("Frame timestamps must increase")
        if self.last_index is not None and index <= self.last_index:
            raise ValueError("Frame indices must increase")
        self.last_timestamp, self.last_index = timestamp, index
        self.frame_times.append(timestamp)
        if not self.active:
            if self.rack_scanner is not None:
                openings = self.rack_scanner.observe(frame, timestamp)
                if openings is not None:
                    self.detector.refresh_rack(frame, timestamp, openings)
                    self.display_result = None
                    self.events.append({"type": "rack_updated", "timestamp": timestamp, "frame": index,
                                        "openings": openings})
            return None
        if self.attempt_seconds is not None and timestamp-self.attempt_started >= self.attempt_seconds:
            self.end_throw(timestamp)
            self.events[-1]['reason']='attempt_timeout'
            return None
        with patch.object(cup_entry_rule, "far_side_crossing", swept_crossing):
            decision = self.detector.update(frame, timestamp, index)
        if decision is None:
            return None
        result = {"type": "decision", "throw_id": self.throw_id, "timestamp": timestamp,
                  "decision": decision}
        self.events.append(result)
        self.display_result = result
        self.active = False
        return result


def draw_gameplay(frame, game, capture_times=None):
    canvas = frame.copy()
    result = game.display_result
    decision = result.get("decision") if result is not None else None
    made = decision is not None and decision["result"] == "make"
    for opening in game.detector.openings:
        center = tuple(int(v) for v in opening["center_px"])
        axes = tuple(max(1, int(v / 2)) for v in opening["axes_px"])
        selected = made and opening["cup_id"] == decision["event"]["opening_id"]
        cv2.ellipse(canvas, center, axes, opening["angle_deg"], 0, 360,
                    (0, 255, 0) if selected else (255, 0, 255), 4 if selected else 2)
        if game.detector.rack_corners is not None:
            label = str(opening["cup_id"])
            origin = (center[0] - 4, center[1] + 4)
            cv2.putText(canvas, label, origin, cv2.FONT_HERSHEY_SIMPLEX, .4, (0, 0, 0), 3)
            cv2.putText(canvas, label, origin, cv2.FONT_HERSHEY_SIMPLEX, .4, (255, 255, 255), 1)
    status = "WATCHING THROW" if game.active else "WAITING: press n before next throw"
    cv2.putText(canvas, status, (10, 25), cv2.FONT_HERSHEY_SIMPLEX, .55, (0, 255, 255), 2)
    diagnostics = game.detector.last_diagnostics
    if game.active and diagnostics is not None:
        point = diagnostics["green_point"]
        if point is not None:
            cv2.circle(canvas, tuple(int(v) for v in point), 6, (255, 255, 0), 2)
        message = "Ball point: " + ("FOUND" if point is not None else "NONE")
        message += " | Geometry: " + diagnostics["geometry_state"]
        cv2.putText(canvas, message, (10, 48), cv2.FONT_HERSHEY_SIMPLEX, .45, (0, 255, 255), 1)
    if len(game.frame_times) > 1:
        fps = (len(game.frame_times) - 1) / (game.frame_times[-1] - game.frame_times[0])
        cv2.putText(canvas, f"Analysis FPS: {fps:.1f}", (10, canvas.shape[0] - 35),
                    cv2.FONT_HERSHEY_SIMPLEX, .5, (0, 255, 255), 1)
    if capture_times is not None:
        fps = recent_fps(capture_times)
        lag = max(0., capture_times[-1] - (game.last_timestamp or 0.))
        if fps is not None:
            cv2.putText(canvas, f"Camera FPS: {fps:.1f} | backlog: {lag:.2f}s", (10, canvas.shape[0] - 15),
                        cv2.FONT_HERSHEY_SIMPLEX, .5, (0, 255, 255), 1)
    if result is not None:
        outcome = decision["result"] if decision is not None else None
        text = {"make": "MAKE", "miss": "MISS", None: "NO CONFIRMATION"}.get(outcome, "UNCERTAIN")
        color = (0, 255, 0) if made else (0, 200, 255)
        font = cv2.FONT_HERSHEY_SIMPLEX
        scale = min(2., frame.shape[1] * .85 / cv2.getTextSize(text, font, 1., 3)[0][0])
        (width, height), _ = cv2.getTextSize(text, font, scale, 3)
        origin = ((frame.shape[1] - width) // 2, max(height + 35, frame.shape[0] // 2))
        cv2.putText(canvas, text, origin, font, scale, (0, 0, 0), 7)
        cv2.putText(canvas, text, origin, font, scale, color, 3)
    return canvas


def save_make_events(folder, events):
    """Stage confirmed makes in the JSON format intended for the server."""
    payloads = []
    for event in events:
        if event["type"] == "decision" and event["decision"]["result"] == "make":
            payloads.append({"event": "make", "cup_id": event["decision"]["event"]["opening_id"]})
    atomic_json(folder / "make_events.json", payloads)


def save_events(folder, game):
    atomic_json(folder / "events.json", {"events": game.events,
                "unfinished_throw": game.throw_id if game.active else None})
    save_make_events(folder, game.events)


def main():
    # Match the replay benchmark; extra OpenCV workers can add latency on the Mac.
    cv2.setNumThreads(1)
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--camera", type=int)
    source.add_argument("--recording", type=Path, help="Folder containing video.avi and frame_times.csv")
    parser.add_argument("--camera-fps", type=float, default=90.,
                        help="Requested camera frame rate (default: 90); actual timing is measured separately")
    parser.add_argument("--camera-check-scale", type=float, choices=(1., .5), default=1.,
                        help="Experimental camera movement check resolution; ball images stay full size")
    parser.add_argument("--workspace", type=int, nargs=4, metavar=("X0", "Y0", "X1", "Y1"))
    parser.add_argument("--ball-view", type=int, nargs=4, metavar=("X0", "Y0", "X1", "Y1"),
                        help="Ball search area, including the approach; defaults to the full image")
    parser.add_argument("--select-ball-view", action="store_true",
                        help="Draw the ball search area before starting capture")
    rack = parser.add_mutually_exclusive_group()
    rack.add_argument("--rack-ids", action="store_true", help="Click cup 9 and cup 0 to orient the full rack")
    rack.add_argument("--rack-corners", type=int, nargs=4, metavar=("X9", "Y9", "X0", "Y0"),
                      help="Use image coordinates for cup 9 and cup 0")
    parser.add_argument("--cup-min-value", type=int, default=170,
                        help="Cup-opening brightness cutoff (default 170; shaded cups may need 160)")
    parser.add_argument("--ball-model", type=Path, help="Experimental unified multicolor observer model")
    parser.add_argument("--experimental-outcomes", action="store_true",
                        help="Enable seated-ball recovery and measured MISS decisions")
    parser.add_argument("--attempt-seconds", type=float, default=8., help="End unconfirmed attempts after this many seconds; not a verified miss")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if not 0 < args.camera_fps <= 240:
        parser.error("--camera-fps must be between 0 and 240")
    if args.select_ball_view and args.ball_view:
        parser.error("Choose either --ball-view or --select-ball-view")
    if args.experimental_outcomes and args.ball_model is None:
        parser.error("--experimental-outcomes requires --ball-model")
    if not 0 <= args.cup_min_value <= 255:
        parser.error("--cup-min-value must be between 0 and 255")
    if not math.isfinite(args.attempt_seconds) or args.attempt_seconds <= 0:
        parser.error('--attempt-seconds must be positive and finite')
    args.output.mkdir(parents=True, exist_ok=False)
    model = json.loads((HERE / "data/test_sessions/tonight/development_diagnostics/retention_fit_v1/model.json").read_text())
    scorer = ContextScorer(*[json.loads(p.read_text()) for p in MODEL_FILES])
    times = None
    if args.recording:
        with (args.recording / "frame_times.csv").open() as file:
            times = [float(r["seconds_since_recording_start"]) for r in csv.DictReader(file)]
        cap = cv2.VideoCapture(str(args.recording / "video.avi"))
    else:
        backend = {"darwin": cv2.CAP_AVFOUNDATION, "linux": cv2.CAP_V4L2}.get(sys.platform, cv2.CAP_ANY)
        cap = cv2.VideoCapture(args.camera, backend)
        cap.set(cv2.CAP_PROP_FRAME_WIDTH, 640)
        cap.set(cv2.CAP_PROP_FRAME_HEIGHT, 480)
        cap.set(cv2.CAP_PROP_FOURCC, cv2.VideoWriter_fourcc(*"MJPG"))
        cap.set(cv2.CAP_PROP_FPS, args.camera_fps)
    game = None
    writer = None
    acquisition = None
    diagnostic_log = None
    captured_times = []
    window = "Gameplay: n new throw | x end attempt | q quit"
    try:
        ok, frame = cap.read()
        if not ok:
            raise RuntimeError("Cannot read the selected camera or recording")
        if times is None:
            negotiated_fps = cap.get(cv2.CAP_PROP_FPS)
            if 0 < negotiated_fps < .85 * args.camera_fps:
                print(f"Camera opened at {negotiated_fps:.0f} FPS (requested {args.camera_fps:.0f}). "
                      "Fast approaches may be missed. Check Camera FPS in the preview before testing.", flush=True)
        workspace = args.workspace
        if workspace is None:
            x, y, w, h = cv2.selectROI("Select rack region, then Enter", frame, showCrosshair=True)
            cv2.destroyWindow("Select rack region, then Enter")
            if not w or not h:
                raise ValueError("Rack selection cancelled")
            workspace = (x, y, x + w, y + h)
        # Use an empty, hands-clear rack as the scene reference.
        cv2.imwrite(str(args.output / "reference.png"), frame)
        ball_view = args.ball_view or (0, 0, frame.shape[1], frame.shape[0])
        if args.select_ball_view:
            title = "Select cups AND ball approach area, then Enter"
            x, y, w, h = cv2.selectROI(title, frame, showCrosshair=True)
            cv2.destroyWindow(title)
            if not w or not h:
                raise ValueError("Ball search selection cancelled")
            ball_view = (x, y, x + w, y + h)
        rack_corners = args.rack_corners
        if args.rack_ids:
            rack_corners = select_rack_corners(frame)
        detector = ShotStream(frame, 0., scorer, model, workspace, ball_view, fast=True,
                              proposal_view=ball_view, appearance_approach=True,
                              camera_check_scale=args.camera_check_scale, cup_min_value=args.cup_min_value,
                              ball_observer_model=json.loads(args.ball_model.read_text()) if args.ball_model else None,
                              experimental_outcomes=args.experimental_outcomes, rack_corners=rack_corners)
        if not detector.openings:
            raise RuntimeError("No cup openings found; check framing and rack selection")
        rack_scanner = IdleRackScanner(detector.openings, workspace, args.cup_min_value) if rack_corners is not None else None
        game = GameplayStream(detector, attempt_seconds=args.attempt_seconds, rack_scanner=rack_scanner)
        diagnostic_log = (args.output / "diagnostics.jsonl").open("w")
        atomic_json(args.output / "configuration.json", {
            "source": str(args.recording) if args.recording else args.camera,
            "workspace": workspace, "ball_view": ball_view, "openings": detector.openings,
            "proposal_view": ball_view, "preview_fps_limit": 15,
            "camera_check_scale": args.camera_check_scale,
            "cup_min_value": args.cup_min_value,
            "ball_model":str(args.ball_model.resolve()) if args.ball_model else None,
            "ball_model_snapshot":json.loads(args.ball_model.read_text()) if args.ball_model else None,
            "experimental_outcomes": args.experimental_outcomes,
            "rack_corners": rack_corners,
            "rack_rescan": rack_scanner is not None,
            "attempt_seconds":args.attempt_seconds,
            "approach_source": "unified classified observations" if args.ball_model else "classified appearance observations; retention features still use green mask",
            "requested_camera_fps": args.camera_fps if times is None else None,
            "backend_reported_camera_fps": cap.get(cv2.CAP_PROP_FPS) if times is None else None,
            "mode": "manual throw boundaries; experimental multicolor" if args.ball_model else "manual throw boundaries; green balls; no_confirmation is not a verified miss"})
        if times is None:
            writer = cv2.VideoWriter(str(args.output / "video.avi"), cv2.VideoWriter_fourcc(*"MJPG"),
                                     args.camera_fps, (frame.shape[1], frame.shape[0]))
            if not writer.isOpened():
                raise RuntimeError("Cannot save raw camera footage")
            writer.write(frame)
            acquisition = FrameCapture(cap, writer.write)
            captured_times = acquisition.timestamps
            acquisition.start()
        index = 0
        print("Press n only when hands are clear and before the throw. Press x after an unconfirmed attempt.", flush=True)
        # The first frame is reference only. Replay pauses so n can be pressed before frame one.
        paused = times is not None
        finished = False
        last_frame = frame
        last_time = 0.
        last_preview = float("-inf")
        while True:
            key = 255
            # Display/event pumping is throttled, not camera acquisition or inference.
            if paused or time.perf_counter() - last_preview >= 1 / 15:
                canvas = draw_gameplay(last_frame, game, captured_times if acquisition else None)
                if finished:
                    cv2.putText(canvas, "END OF RECORDING: q to quit", (10, canvas.shape[0] - 15),
                                cv2.FONT_HERSHEY_SIMPLEX, .55, (0, 255, 255), 2)
                cv2.imshow(window, canvas)
                key = cv2.waitKey(1 if times is None else 10) & 0xFF
                last_preview = time.perf_counter()
            if key == ord("q"):
                break
            if key == ord("n") and not game.active and not finished:
                if acquisition and captured_times[-1] - last_time > .15:
                    print("Catching up: wait until backlog is below 0.15s, then press n.", flush=True)
                else:
                    game.begin_throw(last_frame, last_time)
                    save_events(args.output, game)
                    paused = False
            if key == ord("x"):
                game.end_throw(last_time)
                save_events(args.output, game)
            if key == ord(" ") and times is not None and not finished:
                paused = not paused
            if paused:
                continue
            if acquisition is not None:
                captured = acquisition.read()
                if captured is None:
                    continue
                index, timestamp, raw = captured
            else:
                ok, raw = cap.read()
                if not ok:
                    if index + 1 != len(times):
                        raise ValueError("Recording frame count does not match its timestamps")
                    finished = paused = True
                    continue
                index += 1
                if index >= len(times):
                    raise ValueError("Recording contains more frames than timestamps")
                timestamp = times[index]
            was_active = game.active
            event_count = len(game.events)
            result = game.update(raw, timestamp, index)
            if was_active:
                diagnostic_log.write(json.dumps({"frame": index, "timestamp": timestamp,
                    "throw_id": game.throw_id, "processing_backlog_seconds":
                    max(0., captured_times[-1] - timestamp) if acquisition else 0.,
                    "evidence": detector.last_diagnostics, "brief_state": detector.brief.state,
                    "retention_pending": detector.retention.pending}) + "\n")
            if result:
                print(json.dumps(result), flush=True)
                save_events(args.output, game)
                last_preview = float("-inf")
            elif len(game.events) != event_count:
                print(json.dumps(game.events[-1]), flush=True)
                save_events(args.output, game)
                last_preview = float('-inf')
            last_frame, last_time = raw, timestamp
    finally:
        if acquisition is not None:
            acquisition.stop()
            atomic_json(args.output / "capture_summary.json", {
                "recorded_frames": len(captured_times),
                "last_processed_frame": game.last_index if game else None,
                "unprocessed_buffered_frames": acquisition.frames.qsize(),
                "error": str(acquisition.error) if acquisition.error else None,
                "timestamps": "Camera read completion times, not sensor exposure times"})
        cap.release()
        if writer is not None:
            writer.release()
            with (args.output / "frame_times.csv").open("w") as file:
                out = csv.writer(file)
                out.writerow(["frame_index", "seconds_since_recording_start"])
                out.writerows(enumerate(captured_times))
        cv2.destroyAllWindows()
        if diagnostic_log is not None:
            diagnostic_log.close()
        if game is not None:
            # An unfinished attempt remains unfinished, rather than becoming a miss on quit.
            save_events(args.output, game)


if __name__ == "__main__":
    main()
