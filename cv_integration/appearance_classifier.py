"""Logistic scoring of motion proposals using measured image appearance."""

import json
from pathlib import Path

import cv2
import numpy as np

from motion_candidates import generate_motion_candidates, generate_motion_gated_candidates, ProposalSizeLimits

FEATURE_NAMES = ["log_area", "roundness", "aspect", "fill", "blue", "green", "red",
                 "saturation", "value", "gray_std", "surround_contrast", "background_change"]


def propose_regions(current, previous, background, size_limits=None):
    max_area, max_side = (size_limits or ProposalSizeLimits()).pixel_limits(current.shape)
    appearance, _ = generate_motion_gated_candidates(current, previous, background, max_area=max_area)
    motion, _ = generate_motion_candidates(current, previous, max_area=max_area)
    candidates = []
    for candidate in appearance + motion:
        x, y, width, height = candidate["bbox"]
        if not 5 <= candidate["area"] <= max_area:
            continue
        if max(width, height) > max_side or max(width, height) / max(1, min(width, height)) > 5:
            continue
        if any(np.linalg.norm(np.array(c["center"]) - candidate["center"]) < 5 for c in candidates):
            continue
        candidates.append(candidate)
    return candidates


def appearance_features(frame, background, candidate):
    x, y, width, height = candidate["bbox"]
    mask = np.zeros((height, width), np.uint8)
    local = candidate["contour"] - np.array([[[x, y]]], dtype=np.int32)
    cv2.drawContours(mask, [local], -1, 255, -1)
    crop = frame[y:y + height, x:x + width]
    pixels = crop[mask > 0]
    color = pixels.mean(axis=0) / 255
    hsv = cv2.cvtColor(crop, cv2.COLOR_BGR2HSV)[mask > 0]
    gray = cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY)[mask > 0]
    perimeter = cv2.arcLength(candidate["contour"], True)
    region = frame[max(0, y - 5):y + height + 5, max(0, x - 5):x + width + 5]
    contrast = np.linalg.norm(color - np.median(region.reshape(-1, 3), axis=0) / 255)
    change = cv2.absdiff(crop, background[y:y + height, x:x + width])[mask > 0].mean() / 255
    return np.array([
        np.log1p(candidate["area"]), 4 * np.pi * candidate["area"] / max(perimeter ** 2, 1),
        max(width, height) / max(1, min(width, height)), candidate["area"] / (width * height),
        *color, hsv[:, 1].mean() / 255, hsv[:, 2].mean() / 255,
        gray.std() / 255, contrast, change,
    ], dtype=float)


class AppearanceClassifier:
    def __init__(self, path):
        model = json.loads(Path(path).read_text())
        if model["feature_names"] != FEATURE_NAMES:
            raise ValueError("Model feature order does not match the extractor")
        self.mean = np.array(model["mean"])
        self.std = np.array(model["std"])
        self.weights = np.array(model["weights"])
        self.bias = model["bias"]
        self.threshold = model["threshold"]

    def score(self, frame, background, candidate):
        features = appearance_features(frame, background, candidate)
        z = self.weights @ ((features - self.mean) / self.std) + self.bias
        return float(1 / (1 + np.exp(-np.clip(z, -60, 60))))
