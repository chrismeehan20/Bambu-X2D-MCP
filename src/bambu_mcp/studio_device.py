"""Regular-mode adjustments in Studio, restricted to named Accessibility controls.

Studio versions expose different portions of the Device tab. Never infer a
heater from row order, use arbitrary keystrokes or click unlabelled icons.
"""
from __future__ import annotations

import re
import time
from dataclasses import dataclass

from . import studio_ui as ui
from .control import ControlError, Unconfirmed


@dataclass(frozen=True)
class Choice:
    labels: tuple[str, ...]
    value: int | None = None


_TARGETS = {
    "main_nozzle_c": ("Main nozzle", "Left nozzle", "Main hotend"),
    "auxiliary_nozzle_c": ("Auxiliary nozzle", "Right nozzle", "Auxiliary hotend"),
    "chamber_c": ("Chamber",),
    "bed_c": ("Bed", "Heatbed", "Heat bed", "Build plate"),
    "left_auxiliary_percent": ("Left auxiliary fan", "Left aux fan"),
    "right_auxiliary_percent": ("Right auxiliary fan", "Right aux fan"),
    "part_cooling_percent": ("Part cooling fan", "Part fan"),
}


def setting(name, value):
    if name == "speed":
        return Choice((f"Print speed {value.title()}", f"Speed {value.title()}"))
    if name == "airflow":
        return Choice((f"Airflow {value.title()}", f"{value.title()} mode"))
    if type(value) is not int:
        raise ValueError("Use a whole number.")
    if name.endswith("_percent"):
        return Choice(_TARGETS[name], max(10, (value + 5) // 10 * 10) if value else 0)
    labels = tuple(f"{part} {suffix}" for part in _TARGETS[name]
                   for suffix in ("temperature", "target temperature"))
    return Choice(labels, value)


def filament(nozzle, slot):
    if slot:
        return Choice((f"Load {slot} into {nozzle} nozzle", f"Load {slot} to {nozzle} nozzle"))
    return Choice((f"Unload {nozzle} nozzle", f"Unload from {nozzle} nozzle"))


def _normalize(text):
    return re.sub(r"\s+", " ", str(text or "")).strip(" :").casefold()


def _verify(desk, window, status):
    if desk.windows() != [window] or not desk._focused(window):
        raise ControlError("Studio's Device window changed or lost focus.")
    if status["state"] in {"PREPARE", "RUNNING", "SLICING", "PAUSE"}:
        desk.job, desk.state = status.get("job"), status["state"]
        ui._check_device(desk, window, "stop")  # identity check only, with all active states allowed
    elif status["state"] not in {"IDLE", "FINISH", "FAILED"}:
        raise ControlError("Unrecognized printer state.")
    else:
        picture = desk.picture(window)
        if window.h <= 80:
            raise ControlError("Studio's Device window is too small.")
        words = desk.words(picture.crop((0, round(36 * picture.height / window.h), picture.width, picture.height)))
        names = [w for w in words if desk.target.matches(w.text)]
        other = [w.text.strip() for w in words if w not in names]
        if (ui._target_issue(other, [w.text for w in names]) or not names[0].confidence >= 0.85
                or not any(_normalize(w.text) in {"idle", "finished", "failed", "print finished", "printing failed"}
                           and w.confidence >= 0.85 for w in words if w not in names)
                or any(_normalize(line) in {"offline", "not connected", "disconnected", "printing",
                                             "paused", "running", "preparing", "slicing"}
                       for line in other)):
            raise ControlError("Studio must show the paired printer and an idle Device tab.")
    if desk.windows() != [window] or not desk._focused(window):
        raise ControlError("Studio changed while verifying the printer.")


def _identify(desk, main, request):
    """A unique labelled, enabled field or button, within this exact window."""
    labels = {_normalize(text) for text in request.labels}
    roles = {"AXButton", "AXRadioButton"} if request.value is None else {"AXTextField", "AXSlider"}
    end = time.monotonic() + 5
    todo, matches = [main.identity], []
    visited = 0
    while todo:
        visited += 1
        if visited > 4000 or time.monotonic() > end:
            raise ControlError("Studio's controls could not be verified in time.")
        element = todo.pop()
        if desk._get(element, "AXHidden"):
            continue
        role = desk._get(element, "AXRole")
        if role in roles and desk._get(element, "AXEnabled"):
            names = {_normalize(desk._get(element, k)) for k in ("AXTitle", "AXDescription", "AXHelp")} - {""}
            title = desk._get(element, "AXTitleUIElement")
            if title is not None:
                names.add(_normalize(desk._get(title, "AXValue")))
            if names & labels:
                box = desk._box(element)
                if (not names <= labels | {"set temperature", "target temperature"} or not box
                        or min(box[2:]) <= 0 or box[0] < main.x or box[1] < main.y
                        or box[0] + box[2] > main.x + main.w or box[1] + box[3] > main.y + main.h):
                    raise ControlError("Studio's control has conflicting labels or bounds.")
                matches.append((element, role, box, desk._get(element, "AXValue")))
        todo.extend(desk._get(element, "AXChildren") or ())
    if len(matches) != 1:
        raise ControlError(f"Studio needs exactly one accessible control labelled {request.labels[0]!r}. "
                           "This layout may require Developer Mode for that operation.")
    return matches[0]


def change(desk, status, request, recheck):
    """Re-resolve the control after querying live telemetry. No positional input or retries."""
    windows = desk.windows()
    if len(windows) != 1 or not windows[0].title or windows[0].title in (ui.SEND_TITLE, ui.STOP_TITLE):
        raise ControlError("Open one Studio Device tab without prompts.")
    main = windows[0]
    desk._front(main)
    _verify(desk, main, status)
    original = _identify(desk, main, request)
    recheck()
    _verify(desk, main, status)
    element, role, box, previous = _identify(desk, main, request)
    if (element, role, box, previous) != original:
        raise ControlError("Studio's device control changed. Check the printer.")
    point = (box[0] + box[2] / 2, box[1] + box[3] / 2)
    desk._window_id(main, point)
    desk._guard(main)
    ax = desk.ax
    if request.value is not None:
        code, writable = ax.AXUIElementIsAttributeSettable(element, "AXValue", None)
        if code or not writable:
            raise ControlError("Studio's displayed target is read-only.")
        if role == "AXSlider":
            if (desk._get(element, "AXMinValue"), desk._get(element, "AXMaxValue")) != (0, 100) or not any(
                    "fan" in label.lower() for label in request.labels):
                raise ControlError("Cannot verify the fan slider range.")
        elif not re.fullmatch(r"[0-9]{1,3}", str(previous)):
            raise ControlError("Studio's current target is unreadable.")
    try:
        if request.value is None:
            error = ax.AXUIElementPerformAction(element, "AXPress")
        else:
            value = request.value if role == "AXSlider" else str(request.value)
            error = ax.AXUIElementSetAttributeValue(element, "AXValue", value)
            if not error and role == "AXTextField":
                _verify(desk, main, status)
                current, kind, bounds, shown = _identify(desk, main, request)
                if (current, kind, bounds, str(shown)) != (element, role, box, value):
                    raise ControlError("Studio changed the selected field or target.")
                desk._window_id(main, point)
                desk._guard(main)
                error = ax.AXUIElementPerformAction(element, "AXConfirm")
        if error:
            raise ControlError("Studio did not confirm the action.")
    except Exception as exc:
        raise Unconfirmed("Studio may have received the adjustment. Check printer_status before doing anything else.") from exc


def observed(status, name, value):
    if name == "speed":
        return status.get("print_speed_level") == value
    if name == "airflow":
        return status.get("airflow") == value
    if name.endswith("_percent"):
        actual = (status.get("fans_percent") or {}).get(name.removesuffix("_percent"))
        value = setting(name, value).value
    elif name.endswith("_nozzle_c"):
        actual = ((status.get("nozzles") or {}).get(name.removesuffix("_nozzle_c")) or {}).get("target_c")
    else:
        actual = status.get(name.removesuffix("_c") + "_target_c")
    return type(actual) in (int, float) and actual == value
