"""Read Studio's custom split Print plate control. Only the labelled half opens a review."""
from __future__ import annotations

import logging
import math
import time

import numpy as np

from . import studio_ui as ui
from .control import ControlError

_log = logging.getLogger("bambu_mcp.print_dialog")


def _crop(picture, window):
    # Limit recognition and any returned evidence to the upper-right Studio toolbar.
    if min(window.w, window.h) < 240:
        raise ui.PrintDialogBlocked("plate_unverified", "The Studio preview window is too small to verify.")
    scale = picture.width / window.w
    if not math.isclose(scale, picture.height / window.h, rel_tol=.01):
        raise ui.PrintDialogBlocked("plate_unverified", "Studio's window and image scales disagree.")
    left = picture.width - round(165 * scale)
    return picture.crop((left, 0, picture.width, round(75 * scale))), left, scale


def _control(toolbar, scale, words):
    """Return state and body bounds in crop pixels. The adjacent arrow stays green when disabled."""
    labels = [w for w in words if ui._same(w.text, "Print plate")]
    if len(labels) != 1 or not labels[0].confidence >= .85:
        return "unverified", None
    word = labels[0]
    pixels = np.asarray(ui._srgb(toolbar), dtype=np.int16)

    def near(rgb):
        return (np.abs(pixels - rgb) <= 25).all(axis=2)

    # Studio 2.9 SideButton normal (light and dark mode) and hover colors. Exclude the pressed shade.
    green = near(ui.GREEN) | near(ui.DARK_GREEN) | near((48, 221, 112))
    candidates = []
    for top, bottom in ui._green_bands(green.sum(axis=1) >= 48 * scale):
        if not (18 * scale <= bottom - top <= 35 * scale and 28 * scale <= top and bottom <= 70 * scale):
            continue
        band = green[top:bottom]
        parts = list(ui._green_bands(band.sum(axis=0) >= 4 * scale))
        for (arrow, edge), (left, right) in zip(parts, parts[1:]):
            if not (16 * scale <= edge - arrow <= 32 * scale and 0 < left - edge <= 6 * scale
                    and 80 * scale <= right - left <= 125 * scale and toolbar.width - right <= 24 * scale
                    and band[:, left:right].mean() >= .60):
                continue
            candidates.append((int(left), int(top), int(right), int(bottom)))
    if len(candidates) != 1:
        # A grey label is diagnostic only. Never infer a click point from disabled pixels.
        x, y = round(word.x0), round(word.y0)
        grey = near((107, 107, 107)) | near((129, 129, 131))
        if (not candidates and 0 < x < toolbar.width and 0 < y < toolbar.height
                and grey[y:round(word.y1), x:round(word.x1)].sum() > 120 * scale**2):
            return "disabled", None
        return "unverified", None
    x0, y0, x1, y1 = candidates[0]
    if not (x0 < word.x0 < word.x1 < x1 and y0 <= word.y0 < word.y1 <= y1
            and word.x0 < (x0 + x1) / 2 < word.x1 and word.y0 < (y0 + y1) / 2 < word.y1
            and word.x1 - word.x0 >= 40 * scale and word.y1 - word.y0 >= 8 * scale):
        return "unverified", None
    return "ready", candidates[0]


def timeout_evidence(desk, main, previous):
    """Read only the original preview. Do not activate or dismiss anything after an uncertain click."""
    try:
        if [w for w in desk.windows() if w.pid == main.pid] == [main]:
            crop, _, _ = _crop(desk.picture(main), main)
            if [w for w in desk.windows() if w.pid == main.pid] == [main]:
                focused = desk._focused(main)
                _log.info("pid=%s result=dialog_timeout preview_focused=%s", main.pid, focused)
                detail = "Studio still has focus." if focused else "Studio lost focus while waiting."
                return crop, detail + " The picture shows the toolbar after the wait."
    except Exception as exc:
        # Diagnostic failures must not hide the original timeout or prevent the cross-client pause.
        _log.info("pid=%s toolbar_unavailable=%s", main.pid, type(exc).__name__)
    detail = " The picture shows the last toolbar check before the click." if previous is not None else ""
    return previous, "The preview could not be verified again." + detail


def open_plate(desk, main, deadline):
    """Wait for stable readiness, check again on hover and issue at most one opening click."""
    last = None
    state = "unverified"
    previous = None

    def guard():
        ui._windows(desk, main)
        if not desk._focused(main):
            raise ui.PrintDialogBlocked("plate_focus", "Studio lost focus before Print plate. No click was made.", last)

    def read():
        nonlocal last, state
        guard()
        last, left, scale = _crop(desk.picture(main), main)
        state, bounds = _control(last, scale, desk.words(last))
        guard()
        return (bounds, left, scale) if bounds else None

    try:
        desk._front(main)
        while time.monotonic() < deadline:
            ready = read()
            if ready is not None and ready == previous:
                break
            previous = ready
            desk.pause(.4)
        else:
            detail = ("Print plate stayed disabled." if state == "disabled" else
                      "The enabled Print plate button could not be verified.")
            reason = "plate_disabled" if state == "disabled" else "plate_unverified"
            raise ui.PrintDialogBlocked(reason,
                                        detail + " Check Studio's Preview tab and wait for the slice to finish.", last)

        (x0, y0, x1, y1), left, scale = ready
        point = ((left + (x0 + x1) / 2) / scale, (y0 + y1) / (2 * scale))

        def check_hover():
            current = read()
            # A rounded hover edge can differ by a pixel. Keep the original point and verify the same body.
            if (not current or current[1:] != ready[1:]
                    or any(abs(a - b) > scale for a, b in zip(current[0], ready[0]))):
                raise ui.PrintDialogBlocked("plate_changed", "Print plate changed during hover. No click was made.", last)

        if time.monotonic() >= deadline:
            raise ui.PrintDialogBlocked("plate_expired", "The Print plate check expired before clicking.", last)
        try:
            desk.click(main, *point, deadline=deadline, verify_hover=check_hover)
        except ui.BeforeInput as exc:
            raise ui.PrintDialogBlocked("plate_input_blocked", f"Print plate was not clicked. {exc}", last) from exc
        except ui.Refused:
            raise
        except Exception as exc:
            raise ui.PrintDialogBlocked("plate_unconfirmed", "The Print plate click could not be confirmed. "
                                        "Check for a delayed dialog. Send was not pressed.", last) from exc
        _log.info("pid=%s result=plate_clicked", main.pid)
        return last
    except ui.Refused:
        raise
    except (ControlError, OSError) as exc:
        raise ui.PrintDialogBlocked("plate_unverified", f"Could not verify Print plate. {exc}", last) from exc
