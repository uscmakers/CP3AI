"""Experimental current-frame color clustering inside motion proposal windows.

No fixed ball hue, annotations, cup IDs, or trajectory guesses are inputs. Color
clusters are only candidate regions; they must still be classified and tracked.
"""

import cv2
import numpy as np

from motion_candidates import ProposalSizeLimits


def squared_color_distances(values, centers):
    """N-by-K distances, avoiding an N-by-K-by-3 temporary array."""
    distances = (values[:, 0, None] - centers[None, :, 0]) ** 2
    distances += (values[:, 1, None] - centers[None, :, 1]) ** 2
    distances += (values[:, 2, None] - centers[None, :, 2]) ** 2
    return distances


def cluster_colors(pixels, count=4, iterations=8):
    """Small deterministic k-means in Lab color space; no semantic labels."""
    values = np.asarray(pixels, dtype=np.float32)
    if values.ndim != 2 or values.shape[1] != 3 or not len(values):
        raise ValueError("Expected a nonempty N-by-3 pixel matrix")
    if count < 1:
        raise ValueError("Cluster count must be positive")
    # Farthest-point initialization avoids global RNG changes and repeatability
    # differences across runs. The first center is an actual near-mean pixel.
    mean = values.mean(axis=0)
    centers = [values[np.argmin(np.sum((values - mean) ** 2, axis=1))]]
    while len(centers) < count:
        distances = np.min(squared_color_distances(values, np.asarray(centers)), axis=1)
        farthest = int(np.argmax(distances))
        if distances[farthest] < 1:
            break
        centers.append(values[farthest])
    centers = np.asarray(centers)
    for _ in range(iterations):
        labels = np.argmin(squared_color_distances(values, centers), axis=1)
        updated = centers.copy()
        for i in range(len(centers)):
            if np.any(labels == i):
                updated[i] = values[labels == i].mean(axis=0)
        if np.max(np.abs(updated - centers)) < .1:
            centers = updated
            break
        centers = updated
    labels = np.argmin(squared_color_distances(values, centers), axis=1)
    return labels, centers


def segment_local_candidates(current, background, proposals, clusters=4):
    """Split proposed search windows using current appearance, not change blobs."""
    if current.shape != background.shape:
        raise ValueError("Current and background frames must have matching shapes")
    height, width = current.shape[:2]
    max_area, max_side = ProposalSizeLimits().pixel_limits(current.shape)
    changed = cv2.inRange(cv2.absdiff(current, background), (0, 0, 0), (25, 25, 25)) == 0
    output = []
    for parent_id, parent in enumerate(proposals):
        x, y, box_width, box_height = parent["bbox"]
        left, top = max(0, x - 6), max(0, y - 6)
        right, bottom = min(width, x + box_width + 6), min(height, y + box_height + 6)
        crop = current[top:bottom, left:right]
        if crop.size == 0:
            continue
        lab = cv2.cvtColor(crop, cv2.COLOR_BGR2LAB)
        labels, centers = cluster_colors(lab.reshape(-1, 3), count=clusters)
        labels = labels.reshape(crop.shape[:2])
        parent_mask = np.zeros(crop.shape[:2], np.uint8)
        shifted = parent["contour"] - np.array([[[left, top]]], np.int32)
        cv2.drawContours(parent_mask, [shifted], -1, 255, -1)
        for cluster_id in range(len(centers)):
            mask = (labels == cluster_id).astype(np.uint8) * 255
            mask = cv2.morphologyEx(mask, cv2.MORPH_OPEN, np.ones((3, 3), np.uint8))
            contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
            for local in contours:
                area = cv2.contourArea(local)
                if not 5 <= area <= max_area:
                    continue
                contour = local + np.array([[[left, top]]], np.int32)
                bbox = cv2.boundingRect(contour)
                if max(bbox[2:]) > max_side or max(bbox[2:]) / min(bbox[2:]) > 5:
                    continue
                region = np.zeros_like(mask)
                cv2.drawContours(region, [local], -1, 255, -1)
                pixels = region > 0
                if np.count_nonzero(pixels & (parent_mask > 0)) < 3:
                    continue
                if np.count_nonzero(pixels & changed[top:bottom, left:right]) < max(3, .1 * np.count_nonzero(pixels)):
                    continue
                moments = cv2.moments(contour)
                center = (moments["m10"] / moments["m00"], moments["m01"] / moments["m00"])
                if any(np.linalg.norm(np.array(c["center"]) - center) < 3 for c in output):
                    continue
                output.append({"center": center, "contour": contour, "area": area,
                               "bbox": bbox, "parent_id": parent_id})
    return output
