"""Oracle-position audit of a far-side entry hypothesis, not a shot detector.

Human points are deliberately inputs to isolate geometry from detector failure.
Current ball labels contain no visible-extent/occlusion measurements, so this
audit must not manufacture full entry confirmations from disappearing points.
"""

import csv
import json
from collections import Counter

import cv2
import numpy as np

from cup_geometry import locate_cup_openings, opening_distance, far_side_crossing
from train_appearance_classifier import ROOT as DATASET, load_annotations

ROOT = DATASET.parent
OUTPUT = DATASET / "entry_hypothesis_audit"


def audit_points(labels, times, openings, max_gap=.06):
    entries = []
    previous = None
    active = {}
    for row in sorted(labels, key=lambda r: r["frame_index"]):
        if row["status"] != "visible":
            previous, active = None, {}
            continue
        index, point = row["frame_index"], row["center_px"]
        if previous is not None and times[index] - times[previous["frame_index"]] > max_gap:
            previous, active = None, {}
        if previous is not None:
            for opening in openings:
                identifier = opening["cup_id"]
                if identifier in active:
                    entry = entries[active[identifier]]
                    if opening_distance(point, opening) <= 1:
                        if point[1] > entry["entry_point"][1]:
                            entry["nearward_progress_observed"] = True
                            entry["progress_frame"] = index
                    else:
                        active.pop(identifier)
                if far_side_crossing(previous["center_px"], point, opening):
                    entries.append({"cup_id": identifier, "before_frame": previous["frame_index"],
                                    "entry_frame": index, "entry_point": point,
                                    "nearward_progress_observed": False, "progress_frame": None})
                    active[identifier] = len(entries) - 1
        previous = row
    return entries


def contact_sheet(capture, event, openings, path):
    # Outcome/event labels select diagnostic pictures only, not geometric signals.
    centers = np.array([o["center_px"] for o in openings])
    left = max(0, int(centers[:, 0].min()) - 95)
    right = min(640, int(centers[:, 0].max()) + 95)
    top = max(0, int(centers[:, 1].min()) - 110)
    bottom = min(480, int(centers[:, 1].max()) + 95)
    count = int(capture.get(cv2.CAP_PROP_FRAME_COUNT))
    panels = []
    for offset in (-12, -10, -8, -6, -4, -2, 0, 2, 4, 6, 8, 12):
        index = max(0, min(count - 1, event + offset))
        capture.set(cv2.CAP_PROP_POS_FRAMES, index)
        ok, frame = capture.read()
        if not ok:
            raise RuntimeError(f"Missing review frame {index}")
        for opening in openings:
            cv2.ellipse(frame, (tuple(opening["center_px"]), tuple(opening["axes_px"]), opening["angle_deg"]),
                        (255, 160, 0), 1)
        crop = frame[top:bottom, left:right]
        scale = min(320 / crop.shape[1], 280 / crop.shape[0])
        resized = cv2.resize(crop, (round(crop.shape[1] * scale), round(crop.shape[0] * scale)))
        canvas = np.zeros((310, 320, 3), np.uint8)
        canvas[30:30 + resized.shape[0], :resized.shape[1]] = resized
        cv2.putText(canvas, f"frame {index} ({offset:+d})", (8, 21), cv2.FONT_HERSHEY_SIMPLEX, .5, (255, 255, 255), 1)
        panels.append(canvas)
    image = np.vstack([np.hstack(panels[start:start + 4]) for start in (0, 4, 8)])
    if not cv2.imwrite(str(path), image):
        raise RuntimeError(f"Cannot save {path}")


def main():
    cv2.setNumThreads(1)
    OUTPUT.mkdir(exist_ok=True)
    split = json.loads((DATASET / "split.json").read_text())
    annotations = load_annotations(dense=True)
    rows = []
    for clip in split["development"]:
        folder = ROOT / "recordings" / clip
        with (folder / "frame_times.csv").open() as file:
            times = [float(r["seconds_since_recording_start"]) for r in csv.DictReader(file)]
        labels = [r for r in annotations if r["clip_id"] == clip]
        capture = cv2.VideoCapture(str(folder / "video.avi"))
        try:
            ok, first = capture.read()
            if not ok:
                raise RuntimeError(clip)
            openings = locate_cup_openings(first)
            if not openings:
                raise RuntimeError(f"No initial openings for {clip}")
            entries = audit_points(labels, times, openings)
            # Posthoc outcomes/cup clicks are never inputs to audit_points().
            truth = json.loads((folder / "ground_truth.json").read_text())
            target = truth["outcome"] in ("make", "bounce_out")
            receiving = truth["receiving_cup_center_px"]
            receiving_id = min(openings, key=lambda o: opening_distance(receiving, o))["cup_id"] if receiving is not None else None
            sheet = OUTPUT / (clip + ".png")
            contact_sheet(capture, truth["event_frame"], openings, sheet)
            rows.append({"clip_id": clip, "original_outcome": truth["outcome"],
                         "entry_counts_as_make_target": target, "human_point_count": len(labels),
                         "target_authority": "provisional_mapping_from_original_outcome_not_new_entry_ground_truth",
                         "openings": openings, "geometry_entries": entries,
                         "far_entry_signal": bool(entries),
                         "far_entry_then_progress_signal": any(e["nearward_progress_observed"] for e in entries),
                         "receiving_cup_snapshot_id_posthoc": receiving_id,
                         "signal_at_receiving_cup": any(e["cup_id"] == receiving_id for e in entries) if receiving_id is not None else None,
                         "full_occlusion_rule_result": "not_evaluable_without_visible_extent_evidence",
                         "contact_sheet": str(sheet)})
        finally:
            capture.release()
    summary = []
    for target in (True, False):
        group = [r for r in rows if r["entry_counts_as_make_target"] == target]
        summary.append({"entry_positive_target": target, "clips": len(group),
                        "far_entry_signal": sum(r["far_entry_signal"] for r in group),
                        "far_entry_then_progress_signal": sum(r["far_entry_then_progress_signal"] for r in group)})
    report = {"scope": "Development-only oracle-position geometry audit and visual occlusion review material, not end-to-end shot accuracy",
              "policy": "Original make and bounce_out labels are positive under the user's temporary rule; original files are not changed",
              "assumptions": "Far side is screen-up for this fixed view. Human centers are assumed correct; initial automatic ellipses are provisional. "
                             "No interpolation/predictions. Adjacent labeled observations must be within .06s. No equator boundary requirement.",
              "summary": summary, "outcomes": dict(Counter(r["original_outcome"] for r in rows)),
              "limitations": "Point labels do not measure progressive physical occlusion; not_visible is not proof of entry. "
                             "Original miss labels may include brief entries and are not verified negatives under the new policy. "
                             "No full-rule make/miss predictions are issued. No thresholds are optimized against outcomes. "
                             "Cup geometry is not human rim ground truth and may become stale. Sparse labels can skip an entry. "
                             "Reserved clips, model weights, human labels, and game rules/files are unchanged.", "clips": rows}
    (OUTPUT / "report.json").write_text(json.dumps(report, indent=2))
    print(json.dumps({k: v for k, v in report.items() if k != "clips"}, indent=2), flush=True)
    for row in rows:
        print(row["clip_id"], row["original_outcome"], row["geometry_entries"], flush=True)


if __name__ == "__main__":
    main()
