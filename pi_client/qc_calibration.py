"""Checkerboard detection and lens correction for QC camera frames."""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any

import cv2
import numpy as np


MIN_CHECKERBOARD_VIEWS = 10


@dataclass(frozen=True)
class CheckerboardView:
    preview: np.ndarray
    corners: np.ndarray | None
    pattern: tuple[int, int]
    resolution: tuple[int, int]


@dataclass(frozen=True)
class DistortionCalibration:
    resolution: tuple[int, int]
    camera_matrix: tuple[tuple[float, ...], ...]
    coefficients: tuple[float, ...]
    rms_error: float

    @classmethod
    def load(cls, payload: Any, resolution: tuple[int, int]) -> DistortionCalibration | None:
        if not isinstance(payload, dict) or payload.get("resolution") != list(resolution):
            return None
        try:
            matrix = np.asarray(payload["camera_matrix"], dtype=np.float64)
            coefficients = np.asarray(payload["coefficients"], dtype=np.float64)
            error = float(payload["rms_error"])
        except (KeyError, TypeError, ValueError, OverflowError):
            return None
        if (
            matrix.shape != (3, 3) or coefficients.shape != (5,) or not np.isfinite(matrix).all()
            or not np.isfinite(coefficients).all() or not math.isfinite(error) or error < 0
            or matrix[0, 0] <= 0 or matrix[1, 1] <= 0 or matrix[2, 2] != 1
        ):
            return None
        return cls(resolution, tuple(map(tuple, matrix.tolist())), tuple(coefficients.tolist()), error)

    def maps(self) -> tuple[np.ndarray, np.ndarray]:
        matrix = np.asarray(self.camera_matrix)
        return cv2.initUndistortRectifyMap(
            matrix, np.asarray(self.coefficients), None, matrix, self.resolution, cv2.CV_16SC2,
        )


def find_checkerboard(frame: np.ndarray, pattern: tuple[int, int]) -> CheckerboardView:
    height, width = frame.shape[:2]
    scale = min(1.0, 960 / max(width, height))
    preview = cv2.resize(frame, None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA)
    gray = cv2.cvtColor(preview, cv2.COLOR_BGR2GRAY)
    flags = cv2.CALIB_CB_ADAPTIVE_THRESH | cv2.CALIB_CB_NORMALIZE_IMAGE | cv2.CALIB_CB_FAST_CHECK
    found, corners = cv2.findChessboardCorners(gray, pattern, flags)
    if not found:
        return CheckerboardView(preview, None, pattern, (width, height))

    cv2.drawChessboardCorners(preview, pattern, corners, True)
    corners *= (width / preview.shape[1], height / preview.shape[0])
    gray_full = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
    term = (cv2.TERM_CRITERIA_EPS | cv2.TERM_CRITERIA_MAX_ITER, 30, 0.01)
    cv2.cornerSubPix(gray_full, corners, (5, 5), (-1, -1), term)
    return CheckerboardView(preview, corners, pattern, (width, height))


def is_new_checkerboard_view(view: CheckerboardView, previous: list[np.ndarray]) -> bool:
    corners = view.corners
    if corners is None:
        return False
    threshold = math.hypot(*view.resolution) * 0.025 * math.sqrt(len(corners))
    return all(
        min(cv2.norm(corners, sample), cv2.norm(corners[::-1], sample)) >= threshold for sample in previous
    )


def calibrate_distortion(
    resolution: tuple[int, int], pattern: tuple[int, int], views: tuple[np.ndarray, ...],
) -> DistortionCalibration:
    if len(views) < MIN_CHECKERBOARD_VIEWS:
        raise ValueError(f"Capture at least {MIN_CHECKERBOARD_VIEWS} checkerboard views.")

    columns, rows = pattern
    points = np.zeros((rows * columns, 3), dtype=np.float32)
    points[:, :2] = np.mgrid[0:columns, 0:rows].T.reshape(-1, 2)
    error, matrix, coefficients, rotations, _ = cv2.calibrateCamera(
        [points] * len(views), list(views), resolution, None, None,
    )
    calibration = DistortionCalibration.load({
        "resolution": list(resolution), "camera_matrix": matrix.tolist(),
        "coefficients": coefficients.ravel().tolist(), "rms_error": error,
    }, resolution)
    normals = [cv2.Rodrigues(rotation)[0][:, 2] for rotation in rotations]
    varied_tilt = any(abs(float(normals[0] @ normal)) <= math.cos(math.radians(10)) for normal in normals[1:])
    if not varied_tilt or calibration is None or error > max(1.0, max(resolution) / 1000):
        raise ValueError("Could not fit the lens accurately. Reset the views and tilt the board at several angles.")
    return calibration
