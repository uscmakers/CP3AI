"""Fit a multicolor appearance prototype without a fixed hue gate; B is never read."""
import argparse
import json
from pathlib import Path
from collections import Counter

import cv2
import numpy as np

from appearance_classifier import FEATURE_NAMES, appearance_features
from fast_stream_ops import fast_ball_regions
from field_test import HERE, atomic_json
from local_segmentation import segment_local_candidates
from motion_candidates import prepare_frame

FEATURE_INDICES = list(range(len(FEATURE_NAMES)))  # Color is a soft learned cue, never a hue gate.


def expand_features(S):
    pairs=[(i,j) for i in range(S.shape[-1]) for j in range(i,S.shape[-1])]
    return np.concatenate([S,np.stack([S[...,i]*S[...,j] for i,j in pairs],axis=-1)],axis=-1)


def local_parent(center, shape, radius=22):
    x, y = center
    h, w = shape[:2]
    left, top = max(0, int(x-radius)), max(0, int(y-radius))
    right, bottom = min(w-1, int(x+radius)), min(h-1, int(y+radius))
    contour = np.array([[[left, top]], [[right, top]], [[right, bottom]], [[left, bottom]]], np.int32)
    return {"contour": contour, "bbox": cv2.boundingRect(contour)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--session", default="nov18_multicolor")
    parser.add_argument("--extra-annotations", type=Path, help="Additional development frame labels")
    parser.add_argument("--output", type=Path, help="Write the model and fitting report to this directory")
    args = parser.parse_args()
    cv2.setNumThreads(1)
    session = HERE / "data/test_sessions" / args.session
    manifest = json.loads((session / "session.json").read_text())
    allowed = {t["clip_id"] for t in manifest["trials"] if t["subset"] == "development"}
    annotations = json.loads((session / "ball_dataset/ball_annotations.json").read_text())
    if args.extra_annotations:
        extra = json.loads(args.extra_annotations.read_text())
        combined = {row["id"]: row for row in annotations}
        combined.update({row["id"]: row for row in extra})
        annotations = list(combined.values())
    if any(a["clip_id"] not in allowed for a in annotations):
        raise ValueError("Evaluation annotations cannot enter fitting")
    base = HERE / "data/video_dataset/cache_classifier_experiment"
    frozen = json.loads((base / "local_appearance_model.json").read_text())
    legacy = [r for r in json.loads((base / "samples.json").read_text()) if r["label"] in (0, 1)]
    fitting = [{**r, "color": "legacy"} for r in legacy if r["clip_id"] in frozen["fit_clips"]]
    validation = [r for r in legacy if r["clip_id"] in frozen["validation_clips"]]
    new = []
    for clip in sorted({a["clip_id"] for a in annotations}):
        labels = [a for a in annotations if a["clip_id"] == clip and a["status"] != "ambiguous"]
        cap = cv2.VideoCapture(str(session / "clips" / clip / "video.avi"))
        try:
            ok, raw = cap.read()
            if not ok:
                raise ValueError(clip)
            background = prepare_frame(raw)
            for a in labels:
                index = a["frame_index"]
                if index == 0:
                    continue
                cap.set(cv2.CAP_PROP_POS_FRAMES, index-1)
                ok, previous = cap.read(); ok2, raw = cap.read()
                if not ok or not ok2:
                    raise ValueError(a["id"])
                previous, current = prepare_frame(previous), prepare_frame(raw)
                proposals = fast_ball_regions(current, previous, background)
                if a["status"] == "visible":
                    # Human centers seed training examples only. Runtime uses past observations.
                    proposals += segment_local_candidates(current, background,
                                                           [local_parent(a["center_px"], current.shape)])
                seen = []
                for p in proposals:
                    if any(np.linalg.norm(np.array(p["center"])-c) < 3 for c in seen):
                        continue
                    seen.append(p["center"])
                    error = np.linalg.norm(np.asarray(p["center"])-a["center_px"]) if a["status"] == "visible" else None
                    if error is not None and 10 < error < 30:
                        continue
                    features=appearance_features(current,background,p)
                    if error is not None and error <= 10:
                        # A nearby cup fragment is not automatically a positive ball example.
                        px,py=map(int,a['center_px'])
                        seed=current[max(0,py-1):py+2,max(0,px-1):px+2].mean(axis=(0,1))/255
                        if cv2.pointPolygonTest(p['contour'],tuple(map(float,a['center_px'])),True)<-1.5 or np.linalg.norm(features[4:7]-seed)>.25:
                            continue
                    x,y,w,h=p["bbox"]
                    if error is not None and error >= 30 and x-5 <= a["center_px"][0] <= x+w+5 and y-5 <= a["center_px"][1] <= y+h+5:
                        continue
                    new.append({"clip_id":clip,"frame_id":a["id"],"color":a["ball_color"],
                                "label":int(error is not None and error <= 10),
                                "features":features.tolist()})
        finally:
            cap.release()
    fitting += new
    X=np.array([r["features"] for r in fitting])[:,FEATURE_INDICES]
    y=np.array([r["label"] for r in fitting]);mean=X.mean(axis=0);std=X.std(axis=0);std[std==0]=1
    S=(X-mean)/std
    S=expand_features(S)
    positives=Counter(r["color"] for r in fitting if r["label"]==1)
    if any(positives[c]==0 for c in ("green","pink","blue")):
        raise ValueError(f"Missing multicolor positives: {positives}")
    balance=np.array([len(y)/(2*len(positives)*positives[r["color"]]) if r["label"] else len(y)/(2*np.sum(y==0)) for r in fitting])
    w=np.zeros(S.shape[1]);bias=0.
    for _ in range(6000):
        predicted=1/(1+np.exp(-np.clip(S@w+bias,-40,40)));error=(predicted-y)*balance
        w-=.02*(S.T@error/len(y)+.01*w);bias-=.02*error.mean()
    V=(np.array([r["features"] for r in validation])[:,FEATURE_INDICES]-mean)/std
    V=expand_features(V)
    vy=np.array([r["label"] for r in validation]);vp=1/(1+np.exp(-np.clip(V@w+bias,-40,40)))
    thresholds=[]
    for t in np.arange(.5,.951,.05):
        tp=int(np.sum((vp>=t)&(vy==1)));fp=int(np.sum((vp>=t)&(vy==0)));fn=int(np.sum((vp<t)&(vy==1)))
        thresholds.append({"threshold":float(t),"tp":tp,"fp":fp,"fn":fn,"precision":tp/max(tp+fp,1),"recall":tp/max(tp+fn,1)})
    threshold=max(thresholds,key=lambda r:(r["precision"]>=.9,r["recall"] if r["precision"]>=.9 else r["precision"],r["precision"]))["threshold"]
    output=args.output or session/'multicolor_model_v1'
    output.mkdir(parents=True, exist_ok=args.output is None)
    model={"feature_indices":FEATURE_INDICES,"feature_names":[FEATURE_NAMES[i] for i in FEATURE_INDICES],"feature_expansion":"quadratic",
           "mean":mean.tolist(),"std":std.tolist(),"weights":w.tolist(),"bias":float(bias),"threshold":threshold,
           "fit_clips":sorted(set(r['clip_id'] for r in fitting)),"validation_clips":frozen['validation_clips'],
           "limits":"Prototype trained using development footage. BGR are soft learned features; no fixed hue gate. B unused for fitting."}
    atomic_json(output/'model.json',model)
    atomic_json(output/'new_samples.json',new)
    report={"fit_samples":len(fitting),"new_samples":len(new),"positive_counts":dict(positives),"thresholds":thresholds,"selected_threshold":threshold,"reserved_B_used":False}
    atomic_json(output/'training_report.json',report);print(json.dumps(report,indent=2))


if __name__=='__main__':main()
