"""Review shot clips and save human ground truth separately from capture metadata."""

import argparse
import csv
import json
from datetime import datetime, UTC
from pathlib import Path

import cv2

ROOT = Path(__file__).resolve().parent / "data" / "recordings"
COLORS = ["unknown", "green", "pink", "blue", "white", "orange", "yellow"]
OUTCOMES = {ord("m"): "make", ord("x"): "miss",
            ord("b"): "bounce_out", ord("u"): "uncertain"}
WINDOW = "Shot review - controls below video"


def save_label(folder, label):
    label["reviewed_at"] = datetime.now(UTC).isoformat()
    label["label_source"] = "human review; not model prediction"
    path = folder / "ground_truth.json"
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(label, indent=2))
    temporary.replace(path)


def review_clip(folder, entry_policy=False, miss_evidence=False):
    capture = cv2.VideoCapture(str(folder / "video.avi"))
    if not capture.isOpened():
        raise RuntimeError(f"Could not open {folder / 'video.avi'}")
    count = int(capture.get(cv2.CAP_PROP_FRAME_COUNT))
    if count < 1:
        capture.release()
        raise RuntimeError(f"No video frames in {folder}")
    times = []
    if (folder / "frame_times.csv").exists():
        with (folder / "frame_times.csv").open() as file:
            times = [float(row["seconds_since_recording_start"])
                     for row in csv.DictReader(file)]
    label_path = folder / "ground_truth.json"
    label = json.loads(label_path.read_text()) if label_path.exists() else {
        "clip_id": folder.name,
        "outcome": None,
        "ball_color": "unknown",
        "receiving_cup_center_px": None,
        "event_frame": None,
        "notes": "",
    }
    if entry_policy and label["ball_color"] == "unknown" and (folder / "metadata.json").exists():
        color = json.loads((folder / "metadata.json").read_text()).get("ball_color", "unknown")
        if color in COLORS:
            label["ball_color"] = color
    index = 0
    playing = False
    message = "Label the actual outcome. Use uncertain if the evidence is insufficient."
    frame_height = [0]
    display_id = json.loads((folder / "trial.json").read_text())["trial_id"] if entry_policy and (folder / "trial.json").exists() else folder.name

    def click(event, x, y, flags, parameter):
        if event == cv2.EVENT_LBUTTONDOWN and 0 <= y < frame_height[0]:
            label["receiving_cup_center_px"] = [x, y]

    cv2.namedWindow(WINDOW, cv2.WINDOW_AUTOSIZE)
    cv2.setMouseCallback(WINDOW, click)
    print(f"Reviewing {folder.name}", flush=True)
    try:
        while True:
            capture.set(cv2.CAP_PROP_POS_FRAMES, index)
            ok, frame = capture.read()
            if not ok:
                raise RuntimeError(f"Could not decode frame {index} in {folder}")
            height, width = frame.shape[:2]
            frame_height[0] = height
            label["frame_size"] = [width, height]
            center = label.get("receiving_cup_center_px")
            if center is not None:
                cv2.drawMarker(frame, tuple(center), (0, 255, 255), cv2.MARKER_CROSS, 16, 2)
            canvas = cv2.copyMakeBorder(frame, 0, 150, 0, 0, cv2.BORDER_CONSTANT)
            seconds = f"{times[index]:.2f}s" if index < len(times) else "time unavailable"
            lines = [
                f"{display_id} | frame {index}/{count - 1} | {seconds}",
                "SPACE play/pause (slow) | d/a +/-1 frame | f/v +/-30 | r restart",
                "m ENTRY | b ENTRY+OUT | x NO ENTRY | z NO THROW | u UNCERTAIN | c color" if entry_policy else "m MAKE | x MISS | b BOUNCE-OUT | u UNCERTAIN | c cycle ball color",
                ("e = first CLEAR MISS evidence; for entry, mark first entry + click cup" if miss_evidence else
                 "Click entered cup; e marks FIRST ENTRY (closest pass for no entry)" if entry_policy else "Click receiving cup for a make | e mark current frame as event"),
                f"Outcome: {label['outcome']} | color: {label['ball_color']} | event: {label['event_frame']}",
                "ENTER save + next | n skip clip | q quit (current edits not saved)",
                message,
            ]
            for row, line in enumerate(lines):
                cv2.putText(canvas, line, (8, height + 18 + row * 19),
                            cv2.FONT_HERSHEY_SIMPLEX, .40, (255, 255, 255), 1)
            cv2.imshow(WINDOW, canvas)
            delay = 33
            if index + 1 < len(times):
                delay = max(1, min(200, int(1000 * (times[index + 1] - times[index]) / .35)))
            key = cv2.waitKey(delay if playing else 0)
            if key == -1:
                if index < count - 1:
                    index += 1
                else:
                    playing = False
                continue
            key &= 0xFF
            if key == ord("q"):
                return False
            if key == ord("n"):
                return True
            if key == ord(" "):
                playing = not playing
            elif key in (ord("a"), ord("d"), ord("v"), ord("f"), ord("r")):
                playing = False
                steps = {ord("a"): -1, ord("d"): 1, ord("v"): -30, ord("f"): 30}
                index = 0 if key == ord("r") else max(0, min(count - 1, index + steps[key]))
            elif key in OUTCOMES or entry_policy and key == ord("z"):
                label["outcome"] = "no_throw" if key == ord("z") else OUTCOMES[key]
                if label["outcome"] not in (("make", "bounce_out") if entry_policy else ("make",)):
                    label["receiving_cup_center_px"] = None
            elif key == ord("c"):
                label["ball_color"] = COLORS[(COLORS.index(label["ball_color"]) + 1) % len(COLORS)]
            elif key == ord("e"):
                label["event_frame"] = index
            elif key in (10, 13):
                playing = False
                if label["outcome"] is None:
                    message = "Choose m, x, b, or u before saving."
                elif label["outcome"] in (("make", "bounce_out") if entry_policy else ("make",)) and label["receiving_cup_center_px"] is None:
                    message = "Click the receiving cup opening before saving a make."
                elif entry_policy and label["outcome"] in ("make", "bounce_out") and label["event_frame"] is None:
                    message = "Mark first entry with e before saving."
                elif miss_evidence and label['outcome']=='miss' and label['event_frame'] is None:
                    message = 'Mark clear miss evidence with e; use u if tracking loss is ambiguous.'
                else:
                    if entry_policy:
                        label["scoring_policy"] = "physical entry counts, including bounce-outs"
                    if miss_evidence:
                        label['event_definition'] = ('first frame with clear observed miss evidence; NOT disappearance alone'
                            if label['outcome']=='miss' else 'first physical entry' if label['outcome'] in ('make','bounce_out') else 'not applicable or uncertain')
                        label['miss_evidence_frame'] = label['event_frame'] if label['outcome']=='miss' else None
                    save_label(folder, label)
                    print(f"Saved {folder.name}: {label['outcome']}", flush=True)
                    return True
    finally:
        capture.release()
        cv2.destroyAllWindows()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--all", action="store_true", help="Include previously reviewed clips")
    parser.add_argument("--entry-policy", action="store_true", help="Bounce-outs require entered cup and entry frame; z labels a no-throw control")
    args = parser.parse_args()
    folders = sorted(p.parent for p in args.root.glob("*/video.avi"))
    pending = [p for p in folders if args.all or not (p / "ground_truth.json").exists()]
    print(f"{len(pending)} clips to review; originals and capture metadata are unchanged.")
    for folder in pending:
        if not review_clip(folder, entry_policy=args.entry_policy):
            break


if __name__ == "__main__":
    main()
