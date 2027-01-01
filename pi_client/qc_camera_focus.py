"""Camera Module 3 focus controls for the QC camera worker."""

from __future__ import annotations

import math
from concurrent.futures import TimeoutError
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class FocusRange:
    minimum: float
    maximum: float
    default: float


@dataclass(frozen=True)
class FocusPreview:
    frame: Any
    limits: FocusRange
    position: float
    autofocus_message: str = ""


class CameraFocus:
    def __init__(self, camera: Any) -> None:
        self.camera = camera
        available = camera.camera_controls
        self.limits = (
            FocusRange(*map(float, available["LensPosition"]))
            if "AfMode" in available and "LensPosition" in available else None
        )
        self.locked_position: float | None = None

    def lock(self, position: float | None) -> float | None:
        """Wait for frames at the requested position before measuring."""
        if self.limits is None:
            if position is not None:
                raise RuntimeError("The camera cannot apply the saved focus position.")
            return None

        target = self.limits.default if position is None else position
        if not self.limits.minimum <= target <= self.limits.maximum:
            raise ValueError("The focus position is outside this camera's range.")
        if target == self.locked_position:
            return target

        from libcamera import controls

        self.locked_position = None
        self.camera.set_controls({"AfMode": controls.AfModeEnum.Manual, "LensPosition": target})
        matching_frames = 0
        for _ in range(16):
            reported = self.camera.capture_metadata(wait=2.0).get("LensPosition")
            if reported is not None and math.isclose(reported, target, rel_tol=0, abs_tol=0.05):
                matching_frames += 1
                if matching_frames == 2:
                    self.locked_position = target
                    return target
            else:
                matching_frames = 0
        raise RuntimeError("The camera lens did not settle at the requested focus position.")

    def preview(self, position: float | None, autofocus: bool) -> FocusPreview:
        if self.limits is None:
            raise RuntimeError("This camera does not support adjustable focus.")

        if position is not None and not self.limits.minimum <= position <= self.limits.maximum:
            position = self.limits.default
        message = ""
        if autofocus:
            self.locked_position = None
            try:
                focused = self.camera.autofocus_cycle(wait=10.0)
            except TimeoutError:
                self.camera.cancel_all_and_flush()
                message = "Autofocus timed out. Try again or adjust focus manually."
            else:
                reported = self.camera.capture_metadata(wait=2.0).get("LensPosition") if focused else None
                if reported is not None and self.limits.minimum <= reported <= self.limits.maximum:
                    position = reported
                    message = "Autofocus complete. Select Save Focus to keep this position."
                else:
                    message = "Autofocus could not find focus. Try again or adjust focus manually."

        target = self.limits.default if position is None else position
        self.lock(target)
        return FocusPreview(self.camera.capture_array(), self.limits, target, message)
