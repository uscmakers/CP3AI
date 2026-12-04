"""Causal position/velocity filtering with explicit, heuristic uncertainty.

This is a constant-velocity Kalman-style model, not a trained trajectory or shot
classifier. Uncertainty is in pixel coordinates and is not calibrated coverage.
"""

import numpy as np


class TrajectoryFilter:
    def __init__(self, center, measurement_covariance, acceleration_std=2500.0):
        self.state = np.array([*center, 0., 0.], dtype=float)
        self.covariance = np.zeros((4, 4))
        self.covariance[:2, :2] = measurement_covariance
        self.covariance[2:, 2:] = np.eye(2) * 400.0 ** 2
        self.acceleration_std = acceleration_std
        self.motion_change = False

    @property
    def position(self):
        return self.state[:2].copy()

    @property
    def velocity(self):
        return self.state[2:].copy()

    def predict(self, dt):
        if not np.isfinite(dt) or dt <= 0:
            raise ValueError("Prediction interval must be positive and finite")
        transition = np.eye(4)
        transition[0, 2] = transition[1, 3] = dt
        acceleration = np.array([[dt ** 2 / 2, 0], [0, dt ** 2 / 2], [dt, 0], [0, dt]])
        process = self.acceleration_std ** 2 * acceleration @ acceleration.T
        self.state = transition @ self.state
        self.covariance = transition @ self.covariance @ transition.T + process
        self.motion_change = False
        return self.position

    def innovation_distance(self, measurement, measurement_covariance):
        residual = np.asarray(measurement) - self.position
        covariance = self.covariance[:2, :2] + measurement_covariance
        return float(residual @ np.linalg.solve(covariance, residual))

    def correct(self, measurement, measurement_covariance):
        measurement = np.asarray(measurement, dtype=float)
        # Unexpected motion can be a bounce OR a bad association. Do not label it
        # a bounce. Increase uncertainty rather than force a smooth trajectory.
        self.motion_change = self.innovation_distance(measurement, measurement_covariance) > 9
        if self.motion_change:
            residual = measurement - self.position
            self.covariance[:2, :2] += np.outer(residual, residual)
            self.covariance[2:, 2:] += np.eye(2) * 400.0 ** 2
        observation = np.eye(2, 4)
        innovation = observation @ self.covariance @ observation.T + measurement_covariance
        gain = np.linalg.solve(innovation, observation @ self.covariance).T
        self.state += gain @ (measurement - observation @ self.state)
        remaining = np.eye(4) - gain @ observation
        # Joseph form preserves covariance symmetry/positive semidefiniteness.
        self.covariance = (remaining @ self.covariance @ remaining.T
                           + gain @ measurement_covariance @ gain.T)
        self.covariance = (self.covariance + self.covariance.T) / 2
        return self.position


def measurement_covariance(contour_moments, compactness):
    """Shape-based localization uncertainty, NOT ball-class probability.

    Elongated regions get more uncertainty along their major axis. This cannot
    determine which end of a streak is the ball or recover an occluded center.
    """
    moments = contour_moments
    area = max(moments["m00"], 1e-6)
    geometry = np.array([[moments["mu20"], moments["mu11"]],
                         [moments["mu11"], moments["mu02"]]]) / area
    values, vectors = np.linalg.eigh(geometry)
    elongation = max(0., values[1] - max(0., values[0]))
    base_variance = 3.0 ** 2 + 36 * max(0., .75 - compactness)
    major_axis = vectors[:, 1]
    return np.eye(2) * base_variance + .25 * elongation * np.outer(major_axis, major_axis)
