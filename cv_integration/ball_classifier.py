import cv2
import math

import numpy as np

# TODO 1: Write extract_candidates(mask).
# Input: a binary image, regardless of how it was generated.
# Use cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE).
# Return a list of (contour, features) pairs using extract_features(contour).
# Ignore contours with zero area or zero perimeter.
# This proposes regions; it does not decide which regions are balls.

def extract_candidates(mask):
    contours, hierarchy = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    contour_feature_pairs = []
    for contour in contours:

        area = cv2.contourArea(contour)
        perimeter = cv2.arcLength(contour, True)

        if (area == 0 or perimeter == 0):
            continue

        features = extract_features(contour)
        contour_feature_pairs.append((contour, features))

    return contour_feature_pairs

# TODO 3: Label real candidates as ball (1) or background (0).
# Save features, label, candidate location, source frame, and recording ID.
# Reserve separate recordings for validation before fitting the model.

# TODO 4: Fit standardize and train using training examples only.
# Save w, bias, mean, std, and the feature order together.
# Standardize new examples with the saved mean/std, not standardize(new_X).

# TODO 5: Evaluate on held-out recordings before tuning further.
# Measure candidate coverage, classifier false positives/false negatives,
# and processing speed separately. Synthetic-shape accuracy is not enough.

# Pick the features for a candidate object P to be x1 = area of P, x2 = roundness of candidate P

# xp = [x_1p, x_2p]T = [area roundness]T

def extract_features(contour):

    area = cv2.contourArea(contour)
    perimeter = cv2.arcLength(contour, True)

    if (perimeter == 0.0):
        return (0.0, 0.0)

    def get_roundness(area, perimeter):
        return ( (4 * math.pi * area) / perimeter**2 )

    roundness = get_roundness(area=area, perimeter=perimeter)

    return (area, roundness)


def standardize(X):
    mean = X.mean(axis=1, keepdims=True)
    std = X.std(axis=1, keepdims=True)
    std = np.where(std == 0, 1.0, std)
    S = (X - mean) / std
    return S, mean, std

def sigmoid(z):
    return 1/(1 + np.exp(-1 * z))

def predict_probabilities(S, w, bias):
    z_arr = w @ S + bias
    y_predicted = sigmoid(z_arr)
    return y_predicted

def binary_cross_entropy(y, y_predicted):
    g = 0

    y_predicted = np.clip(y_predicted, 1e-10, 1 - 1e-10)

    for label, prediction in zip(y, y_predicted):
        g += label * np.log(prediction) + (1 - label) * np.log(1 - prediction)

    g /= -len(y_predicted)

    return g

def compute_gradients(S, y, y_predicted):
    errors = y_predicted - y
    grad_w = (S @ errors) / len(y)
    grad_bias = np.mean(errors)

    return grad_w, grad_bias

def train(S, y, learning_rate, iterations):
    # initialize one zero weight per feature and a zero bias
    w = np.zeros(S.shape[0])
    bias = 0.0

    # create an empty loss-history list
    loss_history = []

    for _ in range(0, iterations):
        y_predicted = predict_probabilities(S, w, bias)
        loss = binary_cross_entropy(y, y_predicted)
        loss_history.append(loss)
        grad_w, grad_bias = compute_gradients(S, y, y_predicted)

        w_new = w - learning_rate * grad_w
        bias = bias - learning_rate * grad_bias
        w = w_new

    return w, bias, loss_history
