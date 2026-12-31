"""Use Studio's own controls only on a verified window, job and printer.

The desktop backend supplies the paired printer and the window identities. A refusal before a command
and an uncertain result after a possible command have different consequences for retries.
"""
from __future__ import annotations

import logging
import math
import re
import time
from dataclasses import dataclass, field
from typing import Any

import numpy as np

from .control import ControlError, Unconfirmed

SEND_TITLE = "Send print job"
STOP_TITLE = "Cancel print"
PRESET_TITLE = "Configuration update"
GREEN = (0, 174, 66)
DARK_GREEN = (33, 164, 82)  # Studio repaints GREEN when macOS is in dark mode.
_log = logging.getLogger("bambu_mcp.print_dialog")


@dataclass(frozen=True)
class Window:
    pid: int
    title: str
    x: float
    y: float
    w: float
    h: float
    # Retain the AX handle so a replacement at the same coordinates doesn't count as the same window.
    identity: Any = field(default=None, repr=False)


@dataclass(frozen=True)
class Word:
    """A line of text in a picture, with its box in pixels."""
    text: str
    x0: float
    y0: float
    x1: float
    y1: float
    confidence: float = 1.0


@dataclass(frozen=True)
class Target:
    serial: str
    studio_name: str = ""

    def __post_init__(self):
        if not re.fullmatch(r"20P[A-Z0-9]{4,29}", self.serial):
            raise ControlError("Studio control needs a paired X2D serial number.")

    def matches(self, line: str) -> bool:
        value = re.sub(r"^(?:printer|device|serial number)(?: name)?\s*[:：]\s*", "", line.strip(), flags=re.I)
        if value == self.serial:
            return True
        # A model alone identifies no particular printer. Accept only the paired printer's unique display name.
        name = self.studio_name.strip() if self.studio_name else ""
        return (len(name) >= 3 and not re.fullmatch(r"(?:Bambu(?: Lab)? )?X2D(?: printer)?", name, re.I)
                and value == name)


class BeforeInput(ControlError):
    """The native click failed before either mouse event was posted."""


class Refused(ControlError):
    """A prompt or mismatch. Never answer an unexpected question for the user."""

    expected_job: str | None = None

    def __init__(self, message: str, picture=None):
        super().__init__(message)
        self.picture = picture


class PrintDialogBlocked(Refused):
    """Studio didn't reach a verified Send dialog. No Send was attempted."""

    def __init__(self, reason: str, message: str, picture=None):
        super().__init__(message, picture)
        self.reason = reason


class PresetQuestion(Refused):
    """An unanswered prompt. Only the separate preset review can authorize a choice."""

    def __init__(self, window, picture):
        super().__init__(f"Studio is showing a preset update. Inspect it with studio_preset_update(process_id={window.pid}) "
                         "and ask the user to choose Install or Cancel in chat.", picture)
        self.pid = window.pid


class AfterPress(Refused, Unconfirmed):
    """A question or failure after pressing. The caller must check status before assuming any outcome."""


def _same(a: str, b: str) -> bool:
    return re.sub(r"\s+", " ", a).strip().casefold() == b.casefold()


def _job(text: str) -> str:
    return re.sub(r"(?:\.gcode(?:\.3mf)?|\.3mf)$", "", text.strip(), flags=re.I)


def _document(title: str) -> str:
    return _job(re.sub(r"\s+[-–—]\s+Bambu\s*Studio(?:\s+\d+(?:\.\d+)*)?$", "", title, flags=re.I))


def _named(text: str, job: str) -> bool:
    # Standalone revision lookups still require the full, delimited prefix of the filename.
    return text == job or (bool(re.fullmatch("[A-Z]{6}", job)) and text.startswith(job + "-"))


def _picture(desk, window: Window):
    try:
        return desk.picture(window)
    except (ControlError, OSError):
        return None


def _windows(desk, main: Window, dialog: Window | None = None, observed: list[Window] | None = None) -> None:
    """Require exactly the expected windows in this process, including any untitled sheets."""
    windows = [w for w in (desk.windows() if observed is None else observed) if w.pid == main.pid]
    for expected in (main, dialog):
        if expected is not None:
            if windows.count(expected) != 1:
                raise Refused("Studio's window changed or is ambiguous. Check it in Studio.")
            windows.remove(expected)
    if windows:
        other = windows[0]
        if len(windows) == 1 and other.title == PRESET_TITLE:
            raise PresetQuestion(other, _picture(desk, other))
        raise Refused(f"Studio is showing {other.title!r}. Show this prompt to the user and wait for their decision.",
                      _picture(desk, other))


def _wait_dialog(desk, main: Window, title: str, end: float, *, toolbar=None) -> Window:
    while time.monotonic() < end:
        observed = desk.windows()
        windows = [w for w in observed if w.pid == main.pid and _same(w.title, title)]
        dialog = windows[0] if len(windows) == 1 else None
        _windows(desk, main, dialog, observed)
        if dialog is not None:
            return dialog
        desk.pause(0.5)
    if title == SEND_TITLE:
        from . import studio_toolbar
        picture, detail = studio_toolbar.timeout_evidence(desk, main, toolbar)
        raise PrintDialogBlocked("dialog_timeout",
                                 "Studio didn't show 'Send print job' in time after one Print plate click. "
                                 f"Check for a delayed dialog or prompt. Send was not pressed. {detail}", picture)
    raise Refused(f"Studio didn't open {title!r} in time. Check the file and printer in Studio.")


def _click_text(desk, window: Window, text: str, words: list[Word], picture, bottom: float = 1) -> bool:
    hits = [w for w in words if _same(w.text, text) and (w.y0 + w.y1) / 2 <= bottom * picture.height]
    if len(hits) != 1 or not hits[0].confidence >= 0.75:
        return False
    w = hits[0]
    desk.click(window, (w.x0 + w.x1) / 2 * window.w / picture.width, (w.y0 + w.y1) / 2 * window.h / picture.height)
    return True


def _srgb(picture):
    """screencapture stores display RGB. Compare Studio colors in sRGB, including on wide-gamut displays."""
    color = picture.convert("RGB")
    profile = picture.info.get("icc_profile")
    if profile:
        from io import BytesIO
        from PIL import ImageCms
        try:
            source = ImageCms.ImageCmsProfile(BytesIO(profile))
            return ImageCms.profileToProfile(color, source, ImageCms.createProfile("sRGB"), outputMode="RGB")
        except (ImageCms.PyCMSError, OSError, TypeError, ValueError) as exc:
            raise Refused("Studio's display color profile couldn't be read.", picture) from exc
    return color


def _green_bands(occupied):
    """Half-open ranges of contiguous rows or columns containing green pixels."""
    edges = np.flatnonzero(np.diff(np.r_[False, occupied, False]))
    return zip(edges[::2], edges[1::2])


def green_button(picture, window: Window, words=()) -> tuple[float, float] | None:
    """Centre in window points of the one enabled green button, if its size and position fit."""
    sx, sy = picture.width / window.w, picture.height / window.h
    if not math.isclose(sx, sy, rel_tol=0.01):
        return None
    top = int(picture.height * 0.7)
    pixels = np.asarray(_srgb(picture.crop((0, top, picture.width, picture.height))), dtype=np.int16)
    mask = (np.abs(pixels - GREEN) <= 45).all(axis=2)
    # Option outlines and links are green too. Require one solid button across the entire footer.
    point = None
    for y0, y1 in _green_bands(mask.any(axis=1)):
        if (y1 - y0) / sy < 20:
            continue
        for x0, x1 in _green_bands(mask[y0:y1].any(axis=0)):
            if (x1 - x0) / sx < 55 or mask[y0:y1, x0:x1].mean() <= 0.6:
                continue
            if point is not None or x0 <= picture.width / 2 or (y1 - y0) / sy > 48 or (x1 - x0) / sx > 150:
                return None
            point = float(x0 + x1) / (2 * sx), float(y0 + y1 + 2 * top) / (2 * sy)
    return point


# ------------------------------------------------------------------ the Send window
_SLOT = re.compile(r"\b(?:HT\s*-\s*[A-H]|[A-D][1-4]|ext(?:ernal)?(?: spool)?"
                   r"(?:[. :(\-/]*(?P<nozzle>main|aux(?:iliary)?)(?: nozzle)?)?)\b", re.I)
_BEDS = {"textured pei": "textured_plate", "engineering": "engineering_plate", "high temp": "hot_plate",
         "smooth pei": "hot_plate", "supertack": "supertack_plate", "cool": "cool_plate", "3d effect": "3d_effect_plate"}


def read_send_window(words: list[Word], name: str = "", target: Target | None = None) -> dict[str, Any]:
    """Keep spool occurrences in visual order, including duplicate slots. Ignore the job/printer names as data."""
    lines = [w.text.strip() for w in sorted(words, key=lambda w: (w.y0, w.x0)) if w.text.strip()]
    names, data, printers = [], [], []
    for line in lines:
        job = _job(re.sub(r"^(?:job|task|print)(?: name)?\s*[:：]\s*", "", line, flags=re.I))
        if name and _named(job, name):
            names.append(job)
        elif target and target.matches(line):
            printers.append(line)
        else:
            data.append(line)
    amounts, slots, filaments, plates, beds = [], [], [], [], []
    for line in data:
        amounts.extend(float(m.replace(",", ".")) for m in re.findall(r"(?<![\w.,+-])(\d+(?:[.,]\d+)?)\s*g\b", line, re.I))
        plates.extend(int(n) for n in re.findall(r"\bplate\s*[:#]?\s*(\d{1,3})\b", line, re.I))
        for bed, kind in _BEDS.items():
            if re.search(rf"\b{bed} plate\b", line, re.I):
                beds.append(kind)
        for match in _SLOT.finditer(line):
            slot = re.sub(r"\s", "", match[0]).upper()
            if slot.startswith("EXT"):
                nozzle = (match["nozzle"] or "unknown").lower()
                slot = f"external spool ({'auxiliary' if nozzle == 'aux' else nozzle} nozzle)"
            slots.append(slot)
            label = re.search(r"(?:^|\bfilament\s*)#?(\d{1,3})\s*[:\-→>]*\s*$", line[:match.start()], re.I)
            filaments.append(int(label[1]) if label else None)
    return {"text": lines, "data": data, "names": names, "printers": printers, "plates": plates, "beds": beds,
            "grams": amounts[0] if len(amounts) == 1 else None, "slots": slots, "filaments": filaments,
            "external": any(s.startswith("external") for s in slots)}


def _target_issue(lines: list[str], matches: list[str]) -> bool:
    return len(matches) != 1 or any(re.match(r"^(?:(?:printer|device)(?: name)?|serial number)\s*[:：]\s*\S", line, re.I)
                                    or re.search(r"\b20P[A-Z0-9]{4,29}\b", line, re.I) for line in lines)


def _differences(seen: dict, want: dict) -> list[str]:
    out = []
    job = want.get("job") or want["revision"]
    if len(seen["names"]) != 1 or not _named(seen["names"][0], job):
        out.append(f"it doesn't show the name {job}")
    if want.get("target") and _target_issue(seen["data"], seen["printers"]):
        out.append("it doesn't uniquely identify the paired printer. Select it in Studio and verify its display name")
    if seen["grams"] is None or not isinstance(want.get("grams"), (int, float)) or not math.isfinite(want["grams"]):
        out.append("the filament amount can't be read unambiguously")
    elif seen["grams"] <= 0 or abs(seen["grams"] - want["grams"]) > 0.011:
        out.append(f"it says {seen['grams']:g} g instead of {want['grams']:g} g")
    if seen["slots"] != want["slots"] or not want["slots"]:
        missing = [s for s in want["slots"] if s not in seen["slots"]]
        extra = [s for s in seen["slots"] if s not in want["slots"]]
        if missing:
            out.append(f"it doesn't show spool {', '.join(missing)}")
        if extra:
            out.append(f"it also shows spool {', '.join(extra)}")
        if not extra and not missing:
            out.append("the order or number of spool assignments changed")
    if want.get("filaments") and (any(seen["filaments"]) or len(want["filaments"]) > 1):
        if seen["filaments"] != want["filaments"]:
            out.append("the filament numbers for the spool assignments can't be verified")
    if want.get("plate") and any(n != want["plate"] for n in seen["plates"]):
        out.append("it shows another plate number")
    if want.get("bed") and any(bed != want["bed"] for bed in seen["beds"]):
        out.append("it shows a different build plate")
    if any(re.search(r"\b(?:warning|error|busy|printing|offline|unavailable|mismatch|incompatible|not connected)\b", line, re.I)
           for line in seen["data"]):
        out.append("Studio reports a warning or the printer isn't idle")
    return out


def _open(desk, title: str, want: dict, end: float) -> tuple[Window, Window]:
    """Open Print plate once for the exact, clean sliced file. Never re-slice or replay an input."""
    if hasattr(desk, "bind_document"):
        desk.bind_document(title)
    load_end = min(end, time.monotonic() + 35)
    while time.monotonic() < load_end:
        observed = desk.action_windows(want.get("pid")) if hasattr(desk, "action_windows") else desk.windows()
        found = [w for w in observed if _named(_document(w.title), title)]
        if len(found) > 1:
            raise Refused("The Studio window for this job is ambiguous. Review it again.")
        if found:
            main = found[0]
            if (want.get("pid") not in (None, main.pid)
                    or want.get("document") is not None and want["document"] != main.identity):
                raise Refused("The Studio window for this job was replaced. Review it again.")
            _windows(desk, main)
            started = time.monotonic()
            toolbar = None
            try:
                toolbar = desk.open_print_plate(main, deadline=min(end, started + 20))
                dialog = _wait_dialog(desk, main, SEND_TITLE, min(end, time.monotonic() + 20), toolbar=toolbar)
            except PrintDialogBlocked as exc:
                if exc.picture is None:
                    exc.picture = toolbar
                _log.info("pid=%s result=%s elapsed=%.1fs toolbar=%s", main.pid, exc.reason,
                          time.monotonic() - started, exc.picture is not None)
                raise
            except Refused:
                _log.info("pid=%s result=window_changed_or_prompt elapsed=%.1fs", main.pid,
                          time.monotonic() - started)
                raise
            except (ControlError, OSError) as exc:
                _log.info("pid=%s result=plate_unconfirmed failure=%s", main.pid, type(exc).__name__)
                raise PrintDialogBlocked("plate_unconfirmed",
                                         f"Studio's Print plate action could not be verified. {exc}", toolbar) from exc
            _log.info("pid=%s result=opened elapsed=%.1fs", main.pid, time.monotonic() - started)
            return main, dialog
        desk.pause(0.5)
    raise Refused("Studio doesn't have the unchanged file open. Check the filename and any prompts in Studio.")


_OPTION_LABELS = {"bed_leveling": "Auto Bed Leveling", "flow_calibration": "Flow Dynamics Calibration",
                  "timelapse": "Timelapse"}


def _option_change(picture, dialog, words, key, requested):
    """Find the requested segment only when this whole English option control is legible."""
    title = _OPTION_LABELS[key]

    def matches_heading(text):
        if _same(text, title):
            return True
        partial = re.fullmatch(r"(Flow Dynamics Cal[a-z]*)(?:…|\.\.\.)", text.strip(), re.I)
        return key == "flow_calibration" and partial and title.casefold().startswith(partial[1].casefold())

    headings = [w for w in words if matches_heading(w.text)]
    problem = f"the {title} controls can't be verified"
    if len(headings) != 1 or not headings[0].confidence >= 0.85:
        raise Refused(problem, picture)
    h = headings[0]
    scale = picture.width / dialog.w
    if not math.isclose(scale, picture.height / dialog.h, rel_tol=0.01):
        raise Refused(problem, picture)
    # Studio uses two columns. Never match a neighbouring option or another row.
    choices = [w for w in words if w.text.strip().lower() in ("auto", "on", "off") and w.x0 > h.x1
               and w.x1 < h.x0 + 340 * scale and abs(w.y0 + w.y1 - h.y0 - h.y1) < 12 * scale]
    choices.sort(key=lambda w: w.x0)
    values = [w.text.strip().lower() for w in choices]
    if (values not in (["on", "off"], ["auto", "on", "off"]) or requested not in values
            or any(not w.confidence >= 0.85 for w in choices)):
        raise Refused(problem, picture)
    for a, b in zip(choices, choices[1:]):
        gap = (b.x0 + b.x1 - a.x0 - a.x1) / (2 * scale)
        if not 32 <= gap <= 56:
            raise Refused(problem, picture)

    def selected(w):
        box = tuple(round(n) for n in (w.x0, w.y0, w.x1, w.y1))
        if not (0 <= box[0] < box[2] <= picture.width and 0 <= box[1] < box[3] <= picture.height):
            raise Refused(problem, picture)
        pixels = np.asarray(_srgb(picture.crop(box)), dtype=np.int16)
        return np.count_nonzero((np.abs(pixels - GREEN) <= 58).all(axis=2)) >= 4 * scale**2

    active = [i for i, word in enumerate(choices) if selected(word)]
    if len(active) != 1:
        raise Refused(problem, picture)
    if values[active[0]] != requested:
        return choices[values.index(requested)]
    return None


def _slot_changes(words, seen, want):
    """Only change an explicitly chosen AMS slot. A missing or ambiguous mapping blocks the send."""
    requested = want.get("requested_slots")
    if not requested or len(seen["slots"]) != len(want["slots"]):
        return []
    edits = []
    for number, source, target in zip(want["filaments"], seen["slots"], want["slots"], strict=True):
        if source == target:
            continue
        if requested.get(number) != target or source.startswith("external") or target.startswith("external"):
            return []
        # Require a single card with a short, isolated slot label, never arbitrary surrounding text.
        label = rf"(?:#?{number}\s*[:→]\s*)?{re.escape(source)}"
        matches = [w for w in words if re.fullmatch(label, w.text.strip(), re.I)]
        if len(matches) != 1 or not matches[0].confidence >= 0.9:
            return []
        edits.append((f"filament {number}", matches[0], target))
    return edits


def _choose_slot(desk, main, dialog, target):
    """The popup must itself be an identifiable Studio window. Do not guess at screen coordinates."""
    desk.pause(0.5)
    windows = [w for w in desk.windows() if w.pid == main.pid]
    extra = [w for w in windows if w not in (main, dialog)]
    if (len(windows) != 3 or main not in windows or dialog not in windows or len(extra) != 1
            or extra[0].title not in ("", "AMS Slots")):
        raise Refused("Studio's AMS slot picker couldn't be identified.")
    picker = extra[0]
    picture = desk.picture(picker)
    words = desk.words(picture)
    labels = [w for w in words if _same(w.text, "AMS Slots")]
    matches = [w for w in words if _same(w.text, target)]
    if (len(labels) != 1 or len(matches) != 1 or not min(labels[0].confidence, matches[0].confidence) >= 0.9
            or labels[0].y1 >= matches[0].y0
            or any(re.search(r"\b(?:send|cancel|warning|error|confirm|cannot|unavailable)\b", w.text, re.I)
                   for w in words)
            or [w for w in desk.windows() if w.pid == main.pid] != windows):
        raise Refused(f"Studio couldn't verify {target} in the AMS slot picker.", picture)
    _click_text(desk, picker, target, words, picture)
    desk.pause(0.5)
    _windows(desk, main, dialog)


def _caption_and_cards(desk, picture, dialog, words, job, want) -> list[Word] | None:
    """Read the short labels in Studio's two-column Send layout, independently of dropdown icons.

    The top stripe of a material card is the sliced colour. The lower row is the assigned AMS tray.
    Never infer filament numbers by reading order: Studio groups cards by nozzle.
    Return None if this layout needs card readback and any AMS assignment is unverifiable.
    """
    scale = picture.width / dialog.w
    if not math.isclose(scale, picture.height / dialog.h, rel_tol=0.01):
        return None
    out = list(words)
    for i, line in enumerate(words):
        # Vision can join the edit pencil to the unchanged .gcode filename.
        if (line.y1 < picture.height * .21 and line.confidence >= .9
                and re.fullmatch(re.escape(job) + r"\.gcode\s+[0OQ_./⌕✎]{1,3}", line.text.strip())):
            box = (round(line.x0 - 4 * scale), round(line.y0 - 5 * scale),
                   round(line.x1 - 19 * scale), round(line.y1 + 5 * scale))
            if 0 <= box[0] < box[2] <= picture.width and 0 <= box[1] < box[3] <= picture.height:
                caption = desk.words(picture.crop(box))
                if len(caption) == 1 and caption[0].confidence >= .9 and caption[0].text == job + ".gcode":
                    out[i] = Word(caption[0].text, *box, caption[0].confidence)

    if (not any(_same(w.text, "Filament") for w in out)
            or not any(_same(w.text, "Main Nozzle") for w in out)):
        return out  # Older layouts use explicit numbered assignments.
    ids, colors = want.get("filaments") or [], want.get("colors") or {}
    slots = want.get("slots") or []
    if not ids or len(ids) != len(slots):
        return None
    # External feeds and AMS HT use named labels, not A1–D4 cards. Keep their
    # original text for the existing explicit nozzle and slot checks.
    trays = {n for n, slot in zip(ids, slots) if re.fullmatch(r"[A-D][1-4]", slot)}
    if not trays:
        return out
    if any(not re.fullmatch(r"#[a-fA-F0-9]{6}(?:[Ff]{2})?", colors.get(k) or "") for k in ids):
        return None
    rgb = {n: np.array(list(bytes.fromhex(colors[n][1:7])), dtype=np.int16) for n in ids}
    headers = [w for w in out if w.confidence >= .9 and re.fullmatch(
        r"PLA|PETG|ABS|ASA|TPU|PA|PC|PVA|HIPS", w.text.strip(), re.I)]
    if len(headers) != len(ids):
        return None
    replacements = {}
    assigned = set()
    for header in headers:
        x, y = round((header.x0 + header.x1) / (2 * scale)), round((header.y0 + header.y1) / (2 * scale))

        def region(a, b, c, d):
            return tuple(round(v * scale) for v in (x + a, y + b, x + c, y + d))

        if not (30 < x < dialog.w - 30 and .25 * dialog.h < y < .72 * dialog.h):
            return None
        stripes = [np.asarray(_srgb(picture.crop(region(a, -5, a + 8, 5))), dtype=np.int16)
                   for a in (-26, 18)]
        matches = [n for n, color in rgb.items() if all(
            np.mean((np.abs(stripe - color) <= 12).all(axis=2)) >= .85 for stripe in stripes)]
        if len(matches) != 1 or matches[0] in assigned:
            return None
        number = matches[0]
        assigned.add(number)
        if number not in trays:
            continue
        # Isolate just the tray code between the reel icon and disclosure arrow.
        candidates = [(i, w) for i, w in enumerate(out)
                      if abs((w.x0 + w.x1) / (2 * scale) - (x + 8)) < 9
                      and abs((w.y0 + w.y1) / (2 * scale) - (y + 23)) < 5]
        if len(candidates) != 1:
            return None
        index, line = candidates[0]
        match = re.fullmatch(r"([A-D][1-4])(?:\s*[VYv∨⌄▾▼])?", line.text.strip())
        if not match or line.confidence < .9 or index in replacements:
            return None
        box = region(-6, 10, 14, 36)
        slot = desk.words(picture.crop(box))
        if len(slot) != 1 or slot[0].confidence < .9 or slot[0].text != match[1]:
            return None
        replacements[index] = Word(f"{number}: {match[1]}", *box, slot[0].confidence)
    # Any duplicate, extra or explicitly numbered label elsewhere is still present for _differences.
    return [replacements.get(i, w) for i, w in enumerate(out)]


def _inspect(desk, main: Window, dialog: Window, want: dict, *, prepare=False):
    _windows(desk, main, dialog)
    picture = desk.picture(dialog)
    words = desk.words(picture)
    target = getattr(desk, "target", None)
    job = want.get("job") or _document(main.title)
    words = _caption_and_cards(desk, picture, dialog, words, job, want)
    if words is None:
        # A reel icon can look like a filament number in full-window OCR. Never
        # fall back to that reading after the independent card check failed.
        _windows(desk, main, dialog)
        return picture, None, ["Studio's filament card colours and tray labels couldn't be verified"], []
    seen = read_send_window(words, job, target)
    if (seen["filaments"] and None not in seen["filaments"] and want.get("colors")
            and sorted(seen["filaments"]) == want.get("filaments")):
        seen["slots"] = [slot for _, slot in sorted(zip(seen["filaments"], seen["slots"]))]
        seen["filaments"] = sorted(seen["filaments"])
    changes = _slot_changes(words, seen, want) if prepare and target else []
    expected = {**want, "job": job, "target": target}
    if changes:
        # Validate everything else before opening a picker. Require all desired slots on the final read.
        expected["slots"] = seen["slots"]
    reasons = _differences(seen, expected)
    if (want.get("colors") and any(_same(w.text, "Filament") for w in words)
            and any(_same(w.text, "Main Nozzle") for w in words) and None in seen["filaments"]):
        reasons.append("Studio's filament card colours and tray labels couldn't be verified")
    for word in words:
        if word.confidence >= 0.75:
            continue
        text = word.text.strip()
        if (text in seen["printers"] or job in text or _same(text, "Send")
                or _SLOT.search(text) or re.search(r"\d\s*g\b|\bplate\b", text, re.I)):
            reasons.append("a job detail or printer control couldn't be read confidently")
            break
    point = green_button(picture, dialog, words)
    labels = [w for w in words if _same(w.text, "Send")]
    if not point or len(labels) != 1:
        reasons.append("its Send button can't be pressed")
    elif target:
        label = labels[0]
        x, y = (label.x0 + label.x1) / 2 * dialog.w / picture.width, (label.y0 + label.y1) / 2 * dialog.h / picture.height
        if abs(x - point[0]) > 12 or abs(y - point[1]) > 8:
            reasons.append("the green button isn't labelled Send")
    if not reasons:
        for key, value in want.get("options", {}).items():
            change = _option_change(picture, dialog, words, key, value)
            if change is not None:
                if prepare and target:
                    changes.append((key, change, None))
                else:
                    reasons.append(f"Studio changed {_OPTION_LABELS[key]} after review")
    _windows(desk, main, dialog)
    return picture, point, reasons, changes


def _focus_dialog(desk, main, dialog) -> None:
    """Only raise our exact, unobstructed dialog before reading it or cancelling."""
    _windows(desk, main, dialog)
    front = getattr(desk, "_front", None)
    if front is not None:
        front(dialog)
        _windows(desk, main, dialog)
        if not desk._focused(dialog):
            raise Refused("Studio lost focus before the dialog could be checked. Nothing was sent.")


def _dismiss(desk, main, dialog) -> None:
    _focus_dialog(desk, main, dialog)
    desk.keys(dialog, "escape")
    end = time.monotonic() + 5
    while any(w.pid == main.pid and _same(w.title, SEND_TITLE) for w in desk.windows()):
        if time.monotonic() >= end:
            raise Refused("Studio's Send window didn't close. Close it yourself. Nothing was sent.")
        desk.pause(0.5)


def _review(desk, title: str, want: dict, end: float, keep_open: bool):
    main, dialog = _open(desk, title, want, end)
    try:
        picture, reasons = None, ["it couldn't be read in time"]
        edited = set()
        # Allow a separate readback for each requested selector. The deadline always wins.
        for _ in range(12 + len(want.get("requested_slots", {})) + len(want.get("options", {}))):
            if time.monotonic() >= end:
                break
            desk.pause(2)
            _focus_dialog(desk, main, dialog)
            picture, point, reasons, changes = _inspect(desk, main, dialog, want, prepare=True)
            if reasons:
                continue
            if not changes:
                break
            name, word, slot = changes[0]
            x = (word.x0 + word.x1) / 2 * dialog.w / picture.width
            y = (word.y0 + word.y1) / 2 * dialog.h / picture.height
            if (name in edited or not (0 < x < dialog.w and 0 < y < point[1] - 36)
                    or time.monotonic() >= end):
                raise Refused(f"Studio couldn't verify the requested {name}. Nothing was sent.", picture)
            edited.add(name)
            reasons = [f"the requested {name} has not been verified"]
            desk.click(dialog, x, y)
            if slot:
                _choose_slot(desk, main, dialog, slot)
        if reasons:
            raise Refused(f"Studio's Send window isn't as expected: {', and '.join(reasons)}.", picture)
        if time.monotonic() >= end:
            raise Refused("The Studio check timed out or the confirmation expired. Review it again.", picture)
    except Exception:
        try:
            _dismiss(desk, main, dialog)
        except (ControlError, OSError):
            pass  # Never send Escape to a new prompt or hide the original reason for stopping.
        raise
    if not keep_open:
        _dismiss(desk, main, dialog)
    return picture, main, dialog


def rehearse(desk, title: str, want: dict, seconds: float = 150, *, keep_open: bool = False) -> tuple[Any, Window]:
    """Open and verify the Send dialog, then close it without sending."""
    end = min(time.monotonic() + seconds, want.get("until", math.inf))
    picture, main, dialog = _review(desk, title, want, end, keep_open)
    desk.reviewed_document = main.identity
    return picture, dialog


def send(desk, title: str, want: dict) -> None:
    """Verify twice, including after the final live status check. Never retry an uncertain press."""
    end = min(time.monotonic() + 90, want.get("until", math.inf))
    _, main, dialog = _review(desk, title, want, end, True)
    attempted = False
    try:
        if want.get("before_send"):
            want["before_send"]()
        # The live printer check can outlast Studio's focus. Raise before reading,
        # then revalidate everything. A later focus change must block the click.
        _focus_dialog(desk, main, dialog)
        picture, point, reasons, _ = _inspect(desk, main, dialog, want)
        if reasons:
            raise Refused(f"Studio's Send window changed: {', and '.join(reasons)}.", picture)
        if time.monotonic() >= end:
            raise Refused("The Studio check timed out or the confirmation expired. Review it again.", picture)
        attempted = True
        try:
            desk.click(dialog, *point, deadline=end)
        except BeforeInput as exc:
            attempted = False
            raise Refused(f"Studio blocked the Send click ({exc}). Nothing was sent.", picture) from exc
        desk.pause(2)
        question = next((w for w in desk.windows() if w.pid == main.pid and w not in (main, dialog)), None)
        if question:
            raise AfterPress(f"Studio is asking something after Send ({question.title!r}). Nothing was answered. Check Studio "
                             "and the printer before trying again.", _picture(desk, question))
    except Exception as exc:
        if attempted:
            if isinstance(exc, Unconfirmed):
                raise
            raise Unconfirmed(f"Couldn't confirm Send in Studio ({exc}). Check the printer before trying again.") from exc
        try:
            _dismiss(desk, main, dialog)
        except (ControlError, OSError):
            pass
        raise


# ------------------------------------------------------------------ the Device tab
def for_job(desk, status: dict, *, before_press=None):
    """Bind the Device tab to the job reported by the paired printer."""
    if getattr(desk, "target", None):
        desk.job = status.get("job")
        desk.state = status.get("state")
        desk.before_press = before_press
        if (isinstance(desk.job, str) and desk.state in ("RUNNING", "PREPARE", "SLICING", "PAUSE")
                and hasattr(desk, "prefer_job_document")):
            desk.prefer_job_document(_job(desk.job))
    return desk


def _check_device(desk, main, action):
    target = getattr(desk, "target", None)
    if not target:
        return
    job, state = getattr(desk, "job", None), getattr(desk, "state", None)
    active = ("RUNNING", "PREPARE", "SLICING")
    if state not in {"pause": active, "resume": ("PAUSE",), "stop": (*active, "PAUSE")}[action]:
        raise ControlError("The printer's state doesn't allow this action in Studio.")
    if not job or "/" in job or target.matches(job):
        raise ControlError("The current print couldn't be identified. Check the printer's screen.")
    # The document in the title bar is not evidence of what the printer is doing.
    image = desk.picture(main)
    if main.h <= 80:
        raise ControlError("The Device tab is too small to verify.")
    words = desk.words(image.crop((0, round(36 * image.height / main.h), image.width, image.height)))
    lines = [w.text.strip() for w in words]
    if any(not w.confidence >= 0.75 and (target.matches(w.text) or _job(w.text) == _job(job)) for w in words):
        raise ControlError("The printer or print name couldn't be read confidently.")
    names = [line for line in lines if target.matches(line)]
    if _target_issue([line for line in lines if line not in names], names):
        raise ControlError("The Device tab doesn't uniquely identify the paired printer.")
    if sum(_job(line) == _job(job) for line in lines) != 1:
        raise ControlError("The Device tab doesn't show the current print.")
    if any(_same(line, state) for line in lines for state in ("Idle", "Offline", "Disconnected", "Not connected")):
        raise ControlError("The Device tab isn't showing an active printer.")


def _confirm_stop(desk, main, asked):
    _windows(desk, main, asked)
    picture = desk.picture(asked)
    words = desk.words(picture)
    lines = [" ".join(w.text.split()).lower() for w in words if w.text.strip()]
    question = " ".join(line for line in lines if line not in ("cancel print", "yes", "no"))
    expected = re.fullmatch(r"(?:are you sure you want|do you want) to (?:stop|cancel) "
                            r"(?:(?:this|the|the current) print(?: job)?|printing)\?", question)
    _windows(desk, main, asked)
    if (not expected or not all(w.confidence >= 0.75 for w in words) or lines.count("yes") != 1
            or lines.count("no") != 1 or not _click_text(desk, asked, "Yes", words, picture)):
        raise ControlError("Studio's stop question couldn't be verified. Answer it yourself in Studio.")


def press_job_button(desk, action: str) -> None:
    """Press one enabled button in the paired printer's Device tab. Never guess between Studio windows."""
    windows = desk.action_windows() if hasattr(desk, "action_windows") else desk.windows()
    if len(windows) != 1 or not windows[0].title or windows[0].title in (SEND_TITLE, STOP_TITLE):
        raise ControlError("Open one Studio window and close any prompts before controlling a print.")
    main = windows[0]
    name = {"pause": "Pause", "resume": "Resume", "stop": "Stop"}[action]
    button = desk.button(main, name)
    if button is None:
        picture = desk.picture(main)
        words = desk.words(picture)
        _windows(desk, main)
        if not _click_text(desk, main, "Device", words, picture, 0.2):
            raise ControlError("Studio's Device tab couldn't be found.")
        end = time.monotonic() + 12
        while button is None and time.monotonic() < end:
            desk.pause(1)
            _windows(desk, main)
            button = desk.button(main, name)
    if button is None:
        raise ControlError(f"Studio's Device tab doesn't show a {name} button that can be pressed.")
    before_press = getattr(desk, "before_press", None)
    if before_press:
        before_press()
    _windows(desk, main)
    if desk.button(main, name) != button:
        raise ControlError(f"Studio's {name} button changed. Check the printer's screen.")
    _check_device(desk, main, action)
    _windows(desk, main)
    try:
        desk.press(button)
        if action == "stop":
            asked = _wait_dialog(desk, main, STOP_TITLE, time.monotonic() + 8)
            if before_press:
                before_press()
            _confirm_stop(desk, main, asked)
    except Unconfirmed:
        raise
    except Exception as exc:
        raise Unconfirmed(f"Couldn't confirm {name} in Studio ({exc}). Check the printer's screen.") from exc
