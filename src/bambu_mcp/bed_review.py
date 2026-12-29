"""Obtain an X2D camera view for visual review. Exposure cannot establish plate occupancy."""
from __future__ import annotations

import io
import time
from collections.abc import Callable

import numpy as np
from PIL import Image

_NOTES = {
    "missing": "No usable camera frame. Check the plate another way.",
    "small": "Camera resolution is too low for a reliable plate review.",
    "dark": "Part of the plate area is too dark to review.",
    "glare": "Glare obscures part of the plate area.",
    "flat": "The plate area lacks visible detail.",
    "reviewable": "Inspect the whole image for objects, purge lines and debris before deciding whether the plate is clear.",
}


def _assess(data: bytes) -> str:
    if not isinstance(data, bytes) or not 0 < len(data) <= 16 * 1024**2:
        return "missing"
    with Image.open(io.BytesIO(data), formats=["JPEG"]) as frame:
        w, h = frame.size
        if w > 4096 or h > 2160:
            return "missing"
        # The X2D looks diagonally down at the plate. Exclude the illuminated
        # rear wall, door and toolhead from the exposure estimate only.
        gray = np.asarray(frame.convert("L"))[h // 2:9 * h // 10, w // 5:4 * w // 5]
    if w < 320 or h < 180:
        return "small"
    # One bright corner can otherwise disguise a largely unlit bed.
    cells = [cell for row in np.array_split(gray, 2) for cell in np.array_split(row, 3, axis=1)]
    if any(np.mean(cell < 32) > 0.35 for cell in cells):
        return "dark"
    if any(np.mean(cell > 235) > 0.35 for cell in cells):
        return "glare"
    low, high = np.percentile(gray, [10, 90])
    edges = max(np.abs(np.diff(gray.astype(np.int16), axis=axis)).mean() for axis in (0, 1))
    return "flat" if high - low < 12 or edges < 1.0 else "reviewable"


def _frame(camera: Callable[[], bytes]) -> tuple[bytes | None, str]:
    try:
        data = camera()
        reason = _assess(data)
        return (None if reason == "missing" else data), reason
    except Exception:
        # Camera and transport errors can contain credentials. Never relay them.
        return None, "missing"


def capture(camera: Callable[[], bytes], illuminate: Callable[[], bool],
            light_state: str | None) -> tuple[bytes | None, dict]:
    """Use timed device callbacks for at most two frames and one lamp request.

    illuminate returns True only after checking the light's reported state.
    Keep the lamp on for review. Return the full, unmodified JPEG if available.
    """
    data, reason = _frame(camera)
    lamp = "unchanged"
    notes = []
    if reason == "dark" and light_state != "on":
        try:
            confirmed = illuminate() is True
        except Exception:
            confirmed = False
        lamp = "turned_on" if confirmed else "unconfirmed"
        if not confirmed:
            notes.append("The chamber light change was not confirmed.")
        # A dropped acknowledgement can still mean the light came on.
        time.sleep(1)
        data, reason = _frame(camera)
    notes.append(_NOTES[reason])
    return data, {"visibility": "reviewable" if reason == "reviewable" else "unclear", "lamp": lamp, "notes": notes}
