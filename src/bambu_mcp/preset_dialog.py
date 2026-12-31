"""Read a known BBL preset update prompt. No desktop access or input events."""
from __future__ import annotations

import math
import re

import numpy as np
from PIL import Image

from .control import ControlError
from .studio_ui import DARK_GREEN, GREEN, PRESET_TITLE, Window, Word, _srgb


_QUESTION = "A new configuration package available, Do you want to install it?"
_HEADING = "The updates for this preset package are as follows:"
_VERSION = re.compile(r"[0-9]{1,4}(?:\.[0-9]{1,4}){2,3}")


def _require(ok, detail):
    if not ok:
        raise ControlError(f"Can't verify the BBL preset update {detail}.")


def _text(value):
    return " ".join(value.split())


def _package(labels):
    """AX exposes the release heading and all its notes as one static text field."""
    _require(len(labels) == 5 and all(isinstance(v, str) for v in labels), "static text")
    fields = [_text(v) for v in labels]
    for expected in (PRESET_TITLE, _QUESTION, "BBL"):
        _require(fields.count(expected) == 1, "identity")
    versions = [v for v in fields if _VERSION.fullmatch(v)]
    _require(len(versions) == 1, "version")
    descriptions = [v.strip() for v in labels if v.strip().startswith(_HEADING)]
    _require(len(descriptions) == 1, "release heading")
    notes = descriptions[0][len(_HEADING):].strip()
    _require(notes and len(notes) <= 4096 and not _VERSION.search(notes), "release notes")
    return versions[0], notes


def _button_bounds(mask, scale, top, widths, detail):
    """Measure a single control from the entire footer. Extra controls widen the bounds."""
    xs = np.flatnonzero(mask.any(axis=0))
    ys = np.flatnonzero(mask.any(axis=1))
    _require(len(xs) and len(ys), detail)
    left, right, up, down = int(xs[0]), int(xs[-1] + 1), int(ys[0]), int(ys[-1] + 1)
    _require(widths[0] <= (right - left) / scale <= widths[1] and 18 <= (down - up) / scale <= 27, detail)
    center = ((left + right) / (2 * scale), (top + (up + down) / 2) / scale)
    return center, np.s_[up:down, left:right]


def _buttons(picture, dialog, scale, ok, cancel):
    # Look between the bottom of the notes pane and the rounded lower window corners.
    top = round((dialog.h - 64) * scale)
    footer = picture.crop((0, top, picture.width, round((dialog.h - 27) * scale)))
    pixels = np.asarray(_srgb(footer), dtype=np.int16)
    low, high = pixels.min(axis=2), pixels.max(axis=2)
    # The footer is mostly empty. In dark mode Studio swaps the paper and ink colors and changes the green.
    # The OK label is paper colored in both modes. The limits allow the same edge blending in each.
    if np.median(high) <= 75:
        accent, paper, ink = DARK_GREEN, high <= 75, low >= 170
    else:
        accent, paper, ink = GREEN, low >= 225, high <= 115
    green = (np.abs(pixels - accent) <= 42).all(axis=2)
    install, fill = _button_bounds(green, scale, top, (50, 61), "OK button")
    dismiss, border = _button_bounds(ink, scale, top, (53, 64), "Cancel button")
    _require(green[fill].mean() >= .75 and paper[border].mean() >= .60, "button styling")
    # The Cancel label must be inside a real outline. Text alone is insufficient.
    frame = ink[border]
    for edge in (frame, frame.T):
        _require(edge[:2 * scale].any(axis=0).mean() >= .55 and edge[-2 * scale:].any(axis=0).mean() >= .55,
                 "Cancel outline")
    for label, (x, y), mask, right_gap, width in (
        (ok, install, paper, 123, (11, 27)), (cancel, dismiss, ink, 55, (29, 47)),
    ):
        _require(abs(dialog.w - x - right_gap) <= 6 and abs(dialog.h - y - 47) <= 5
                 and abs((label.x0 + label.x1) / (2 * scale) - x) <= 3
                 and abs((label.y0 + label.y1) / (2 * scale) - y) <= 3
                 and width[0] <= (label.x1 - label.x0) / scale <= width[1]
                 and 8 <= (label.y1 - label.y0) / scale <= 17, "button position")
        text = mask[round(label.y0) - top:round(label.y1) - top, round(label.x0):round(label.x1)]
        _require(.055 <= text.mean() <= .65, "button label contrast")
    _require(63 <= dismiss[0] - install[0] <= 74 and abs(dismiss[1] - install[1]) <= 2, "button layout")
    return install, dismiss


def recognize(picture: Image.Image, dialog: Window, words: list[Word], labels: list[str]) -> dict:
    """Return verified preset details and button centers in points relative to this window."""
    _require(dialog.title == PRESET_TITLE and 660 <= dialog.w <= 780 and 530 <= dialog.h <= 650, "window")
    scale = round(picture.width / dialog.w)
    _require(scale in (1, 2) and abs(picture.width - dialog.w * scale) <= 1
             and abs(picture.height - dialog.h * scale) <= 1, "display scale")
    version, notes = _package(labels)
    _require(8 <= len(words) <= 34, "visible text")
    for w in words:
        _require(w.text.strip() and 0 <= w.x0 < w.x1 <= picture.width and 0 <= w.y0 < w.y1 <= picture.height
                 and math.isfinite(w.confidence) and .9 <= w.confidence <= 1, "text confidence or placement")

    lines = sorted(words, key=lambda w: (w.y0, w.x0))
    title, question, vendor, number, heading, *body, ok, cancel = lines
    # Vision can put either of two nearby labels a pixel higher than its neighbour.
    vendor, number = sorted((vendor, number), key=lambda w: w.x0)
    ok, cancel = sorted((ok, cancel), key=lambda w: w.x0)
    texts = [_text(w.text) for w in lines]
    for w, expected, x, y in ((title, PRESET_TITLE, 20, 17), (question, _QUESTION, 135, 73),
                              (vendor, "BBL", 135, 104), (number, version, 179, 104),
                              (heading, _HEADING, 135, 150)):
        _require(_text(w.text) == expected and texts.count(expected) == 1
                 and abs(w.x0 / scale - x) <= 9 and abs((w.y0 + w.y1) / (2 * scale) - y) <= 7,
                 "visible package identity")
    _require(vendor.x1 < number.x0 and abs(vendor.y0 - number.y0) <= 5 * scale, "version row")
    _require(_text(ok.text) == "OK" and _text(cancel.text) == "Cancel"
             and texts.count("OK") == texts.count("Cancel") == 1, "button labels")
    _require(all(w.y0 >= heading.y1 - 3 * scale and w.y1 <= (dialog.h - 64) * scale
                 and w.x0 >= 125 * scale and w.x1 <= (dialog.w - 12) * scale for w in body)
             and _text(" ".join(w.text for w in body)) == _text(notes), "visible release notes")
    install, dismiss = _buttons(picture, dialog, scale, ok, cancel)
    return {"version": version, "notes": notes, "install": install, "cancel": dismiss}
