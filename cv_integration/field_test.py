"""Capture, audit, and independently label a fixed 40-trial field session.

No detector runs during capture/review. Existing datasets are never modified.
"""

import argparse
import csv
import hashlib
import json
import shutil
from datetime import datetime, UTC
from pathlib import Path

import cv2
import numpy as np

HERE = Path(__file__).resolve().parent
SESSIONS = HERE / "data" / "test_sessions"
MODEL_FILES = [HERE / "data/video_dataset/cache_classifier_experiment" / name
               for name in ("local_appearance_model.json", "local_with_cache_model.json")]


def atomic_json(path, value):
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(value, indent=2, allow_nan=False))
    temporary.replace(path)


def session_folder(name):
    if not name or Path(name).name != name or name in (".", ".."):
        raise ValueError("Use a simple session name, such as tonight")
    return SESSIONS / name


def fingerprint():
    # All top-level Python includes transitive runtime dependencies and tools.
    paths = sorted(HERE.glob("*.py")) + MODEL_FILES
    return {str(p.relative_to(HERE)): hashlib.sha256(p.read_bytes()).hexdigest() for p in paths}


def verify_freeze(manifest):
    current = fingerprint()
    changed = [p for p, digest in manifest["frozen_files"].items() if current.get(p) != digest]
    if changed:
        raise ValueError("Frozen baseline changed; preserve this session and create a NEW session/version: " + ", ".join(changed))


def trial_plan():
    rows = []
    for setup, subset, count in (("A", "development", 24), ("B", "evaluation", 16)):
        for number in range(1, count + 1):
            if number == 1:
                case, color = "empty rack; no ball or hand for all 8 seconds", "unknown"
            elif number == 2:
                case, color = "hand passes over cups WITHOUT a ball", "unknown"
            elif number == 3:
                case, color = "hold ball above opening, then withdraw; do NOT enter", "green"
            elif number == 4:
                case, color = "move ball across FRONT of cups without entering", "green"
            else:
                color = "green" if number <= (16 if setup == "A" else 12) else ("pink" if number % 2 else "blue")
                case = ("aim for entry", "aim for a clear miss", "aim for a rim graze", "aim for entry")[(number - 5) % 4]
                case += "; target " + ("near row", "middle row", "far row")[(number - 5) % 3]
            rows.append({"trial_id": f"{setup}{number:02d}", "setup": setup, "subset": subset,
                         "instruction": case, "planned_color": color, "clip_id": None})
    return rows


def initialize(name):
    folder = session_folder(name)
    folder.mkdir(parents=True, exist_ok=False)
    (folder / "clips").mkdir()
    frozen = fingerprint()
    for relative in frozen:
        target = folder / "frozen" / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(HERE / relative, target)
    manifest = {"schema_version": 1, "session_id": name, "created_at": datetime.now(UTC).isoformat(),
                "policy": "physical entry counts, including bounce-outs; uncertainty is not a miss",
                "frozen_files": frozen, "trials": trial_plan(),
                "split_rule": "A development; B evaluation uses changed arrangement/view. No predictions shown during capture or labels.",
                "duration_seconds": 8, "requested_fps": 90, "resolution": [640, 480]}
    atomic_json(folder / "session.json", manifest)
    print(f"Created {folder}\n24 development trials (A), 16 evaluation trials (B).")
    return folder


def read_session(name):
    folder = session_folder(name)
    return folder, json.loads((folder / "session.json").read_text())


def witness_note(clip, trial_id):
    """Immediate on-site note, deliberately separate from reviewed video truth."""
    image = cv2.imread(str(clip / "first_frame.png"))
    if image is None:
        raise RuntimeError("Missing raw reference for witness note")
    canvas = cv2.copyMakeBorder(image, 0, 75, 0, 0, cv2.BORDER_CONSTANT)
    for row, line in enumerate((f"{trial_id} SAVED. What physically happened? (raw FIRST-frame reference)",
                                "m entered/stayed | b entered/out | x never entered | z no throw | u unsure",
                                "Press key IN THIS IMAGE WINDOW. Detailed video review happens later.")):
        cv2.putText(canvas, line, (6, image.shape[0] + 18 + row * 22), cv2.FONT_HERSHEY_SIMPLEX, .36, (255, 255, 255), 1)
    outcomes = {ord("m"): "make", ord("b"): "bounce_out", ord("x"): "miss", ord("z"): "no_throw", ord("u"): "uncertain"}
    try:
        while True:
            cv2.imshow("On-site witness note - NOT model prediction", canvas)
            key = cv2.waitKey(20) & 0xFF
            if key in outcomes:
                atomic_json(clip / "witness_note.json", {"trial_id": trial_id, "outcome": outcomes[key],
                            "source": "human on-site observation after capture, not video event annotation",
                            "created_at": datetime.now(UTC).isoformat()})
                return
    finally:
        cv2.destroyAllWindows()


def capture_session(args):
    from record_mac_clip import MacCamera
    import record_ball_cup_clip as recorder
    folder, manifest = read_session(args.session)
    verify_freeze(manifest)
    if args.setup == "B" and not any(t["clip_id"] for t in manifest["trials"] if t["setup"] == "A"):
        raise ValueError("Record setup A first")
    recorder.RESOLUTION = tuple(manifest["resolution"])
    recorder.REQUESTED_FPS = manifest["requested_fps"]
    recorder.DURATION_SECONDS = manifest["duration_seconds"]
    recorder.OUTCOME = "unreviewed"
    camera = MacCamera(args.camera)
    colors = ["green", "pink", "blue", "white", "orange", "yellow", "unknown"]
    try:
        camera.start()
        for trial in manifest["trials"]:
            if trial["setup"] != args.setup or trial["clip_id"] is not None:
                continue
            color = trial["planned_color"]
            print(f"\n{trial['trial_id']}: {trial['instruction']}. Planned color: {color}", flush=True)
            while True:
                frame = camera.capture()
                if frame is None:
                    raise RuntimeError("No camera frame; close other camera apps and check connection")
                canvas = cv2.copyMakeBorder(frame, 0, 75, 0, 0, cv2.BORDER_CONSTANT)
                for row, line in enumerate((f"{trial['trial_id']} | {color} | {trial['instruction']}",
                                            "r RECORD | c actual color | q quit (saved clips stay saved)",
                                            "After RECORDING: wait 2 sec, ONE attempt, leave scene still until saved.")):
                    cv2.putText(canvas, line, (6, frame.shape[0] + 19 + row * 22), cv2.FONT_HERSHEY_SIMPLEX, .36, (255, 255, 255), 1)
                cv2.imshow("Field capture - raw camera, no model", canvas)
                key = cv2.waitKey(1) & 0xFF
                if key == ord("q"):
                    return
                if key == ord("c"):
                    color = colors[(colors.index(color) + 1) % len(colors)]
                if key == ord("r"):
                    if shutil.disk_usage(folder).free < 1024 ** 3:
                        raise OSError("Less than 1 GiB free; free space before recording")
                    cv2.destroyAllWindows()
                    recorder.SETUP_ID = f"{args.session}_{args.setup}"
                    recorder.BALL_COLOR = color
                    recorder.CUP_ID = "unknown_actual_receiving_cup"
                    recorder.NOTES = f"Trial {trial['trial_id']}; intention only: {trial['instruction']}"
                    saved = recorder.record_clip(camera, folder / "clips")
                    trial["clip_id"] = saved.name
                    trial["actual_color"] = color
                    atomic_json(saved / "trial.json", {**trial, "session_id": args.session})
                    atomic_json(folder / "session.json", manifest)
                    print(f"SAVED {trial['trial_id']} -> {saved.name}. Retrieve ball AFTER saving.", flush=True)
                    witness_note(saved, trial["trial_id"])
                    camera.start()
                    break
    finally:
        camera.stop()
        cv2.destroyAllWindows()


def inspect_clip(folder):
    """Decode every frame; report transport/save issues without inventing truth."""
    errors, warnings = [], []
    metadata = json.loads((folder / "metadata.json").read_text())
    with (folder / "frame_times.csv").open() as file:
        stamps = list(csv.DictReader(file))
    indices = [int(r["frame_index"]) for r in stamps]
    times = np.asarray([float(r["seconds_since_recording_start"]) for r in stamps])
    if indices != list(range(len(stamps))):
        errors.append("noncontiguous timestamp indices")
    if len(times) < 2 or not np.isfinite(times).all() or np.any(times < 0) or np.any(np.diff(times) <= 0):
        errors.append("invalid capture timestamps")
    if metadata.get("status") != "complete":
        errors.append("capture was not complete")
    cap = cv2.VideoCapture(str(folder / "video.avi"))
    count, duplicates, previous, size = 0, 0, None, None
    try:
        if not cap.isOpened():
            errors.append("cannot open video")
        while True:
            ok, frame = cap.read()
            if not ok:
                break
            shape = frame.shape[:2]
            if size is not None and size != shape:
                errors.append("frame dimensions changed")
            size = shape
            duplicates += int(previous is not None and np.array_equal(previous, frame))
            previous = frame
            count += 1
    finally:
        cap.release()
    if count != len(stamps) or count != metadata.get("frames_written"):
        errors.append("decoded video / timestamps / metadata frame counts differ")
    if size is not None and list(size[::-1]) != metadata.get("actual_frame_size"):
        errors.append("saved dimensions differ from metadata")
    fps = None
    max_gap = None
    if len(times) >= 2 and not errors:
        fps = float((len(times) - 1) / (times[-1] - times[0]))
        max_gap = float(np.max(np.diff(times)))
        if fps < 60:
            warnings.append("recorded throughput below 60 FPS: inspect blur/coverage before more capture")
        if max_gap > .05:
            warnings.append("capture gap exceeds 50 ms")
    if duplicates:
        warnings.append("identical decoded frames exist; inspect motion sequence (static scene can be identical)")
    truth = None
    if (folder / "ground_truth.json").exists():
        truth = json.loads((folder / "ground_truth.json").read_text())
        if truth.get("outcome") not in ("make", "bounce_out", "miss", "no_throw", "uncertain"):
            errors.append("invalid human outcome")
        event = truth.get("event_frame")
        if event is not None and (not isinstance(event, int) or not 0 <= event < count):
            errors.append("human event outside video")
        if truth.get("outcome") in ("make", "bounce_out"):
            if event is None or truth.get("receiving_cup_center_px") is None:
                errors.append("entry requires event frame and entered-cup click")
            else:
                point = np.asarray(truth["receiving_cup_center_px"])
                if (point.shape != (2,) or not np.isfinite(point).all() or size is None
                        or not (0 <= point[0] < size[1] and 0 <= point[1] < size[0])):
                    errors.append("entered-cup click outside raw frame")
    return {"clip_id": folder.name, "frames": count, "effective_fps": fps,
            "max_capture_gap_seconds": max_gap, "identical_adjacent_frames": duplicates,
            "errors": errors, "warnings": warnings, "human_outcome": truth.get("outcome") if truth else None}


def audit_session(name):
    folder, manifest = read_session(name)
    reports = []
    for trial in manifest["trials"]:
        if trial["clip_id"] is None:
            continue
        try:
            row = inspect_clip(folder / "clips" / trial["clip_id"])
        except (OSError, ValueError, KeyError, cv2.error) as error:
            row = {"clip_id": trial["clip_id"], "errors": [str(error)], "warnings": [], "human_outcome": None}
        reports.append({"trial_id": trial["trial_id"], "subset": trial["subset"], **row})
        print(trial["trial_id"], "ERROR" if row["errors"] else "OK", row.get("frames"), row.get("effective_fps"), row["warnings"])
    linked = {t["clip_id"] for t in manifest["trials"] if t["clip_id"]}
    report = {"recorded": len(reports), "planned": len(manifest["trials"]),
              "pending_labels": sum(r["human_outcome"] is None for r in reports),
              "error_clips": sum(bool(r["errors"]) for r in reports), "clips": reports,
              "unlinked_folders": sorted(p.name for p in (folder / "clips").iterdir() if p.is_dir() and p.name not in linked),
              "limits": "Throughput measures host capture returns, not exposure time or distinct sensor frames. No detection/scoring accuracy is inferred."}
    atomic_json(folder / "audit.json", report)
    print(f"Saved {folder / 'audit.json'}\n{report['recorded']}/40 recorded; {report['pending_labels']} unlabeled; {report['error_clips']} errors.")
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["init", "capture", "audit", "review"])
    parser.add_argument("--session", default="tonight")
    parser.add_argument("--setup", choices=["A", "B"], default="A")
    parser.add_argument("--camera", type=int, default=0)
    parser.add_argument("--all", action="store_true", help="Revisit human labels")
    args = parser.parse_args()
    if args.command == "init":
        initialize(args.session)
    elif args.command == "capture":
        capture_session(args)
    elif args.command == "audit":
        if audit_session(args.session)["error_clips"]:
            raise SystemExit(1)
    else:
        from review_shots import review_clip
        folder, manifest = read_session(args.session)
        print("IMAGE WINDOW keys: m retained entry, b entered then out, x no entry, z no throw, u uncertain.")
        print("Use e at FIRST entry, click entered cup, ENTER saves. Multi-cup ambiguous interaction: u and notes later.")
        for trial in manifest["trials"]:
            if trial["clip_id"] is None:
                continue
            clip = folder / "clips" / trial["clip_id"]
            if args.all or not (clip / "ground_truth.json").exists():
                print(trial["trial_id"], trial["instruction"])
                if not review_clip(clip, entry_policy=True):
                    break


if __name__ == "__main__":
    main()
