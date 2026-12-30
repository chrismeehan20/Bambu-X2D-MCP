"""Read a single Studio process. The caller proves ownership before requesting cleanup."""
from __future__ import annotations

import time
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import unquote, urlsplit

from . import mac_desk
from .control import ControlError


@dataclass(frozen=True)
class StudioWindow:
    title: str
    modified: bool
    blocked: bool
    document: Path | None
    window_id: int | None


def _document(value) -> Path | None:
    """An absent AXDocument is common in Studio. A conflicting URL must never count as absent."""
    if value is None or value == "":
        return None
    text = str(value)
    if not text.startswith("/"):
        parts = urlsplit(text)
        if parts.scheme != "file" or parts.netloc not in ("", "localhost") or parts.query or parts.fragment:
            raise ControlError("Studio's document URL is not a local file.")
        text = unquote(parts.path, errors="strict")
    if not text.startswith("/") or text.startswith("//") or ".." in Path(text).parts or "\0" in text:
        raise ControlError("Studio's document path couldn't be verified.")
    return Path(text)


def _optional(ax, element, key, end):
    # Unsupported attributes are normal. Distinguish them from a stale AX element or a failed read.
    left = end - time.monotonic()
    if left <= 0 or ax.AXUIElementSetMessagingTimeout(element, min(2., left)) != 0:
        raise ControlError("Could not check Studio's window in time.")
    try:
        error, value = ax.AXUIElementCopyAttributeValue(element, key, None)
    finally:
        ax.AXUIElementSetMessagingTimeout(element, 0.)
    if error in (-25205, -25212):  # kAXErrorAttributeUnsupported, kAXErrorNoValue
        return None
    if error == -25204:
        raise mac_desk._AXTimeout("Studio didn't respond to the window check in time.")
    if error:
        raise ControlError(f"Could not verify Studio's {key} attribute.")
    return value


def _visible_window(q, pid, title, bounds):
    """Match the single on-screen document by PID, title and AX bounds. Detect modal panels too."""
    options = q.kCGWindowListOptionOnScreenOnly | q.kCGWindowListExcludeDesktopElements
    matches = []
    blocked = False
    for row in q.CGWindowListCopyWindowInfo(options, q.kCGNullWindowID) or []:
        if row.get("kCGWindowOwnerPID") != pid or row.get("kCGWindowAlpha", 1) <= 0:
            continue
        layer = row.get("kCGWindowLayer", 0)
        if layer == 8:  # Studio's wxWidgets dialogs
            blocked = True
        if layer:
            continue
        box = row["kCGWindowBounds"]
        off = sum(abs(box[key] - x) for key, x in zip(("X", "Y", "Width", "Height"), bounds))
        if off <= 4 and row.get("kCGWindowName") == title and row.get("kCGWindowNumber", 0) > 0:
            matches.append(int(row["kCGWindowNumber"]))
        else:
            blocked = True
    return (matches[0], blocked) if len(matches) == 1 else (None, True)


def _inspect(desk, pid, end):
    if type(pid) is not int or pid <= 0 or not desk.ax.AXIsProcessTrusted() or desk._studio_pids().count(pid) != 1:
        raise ControlError("Studio's process or Accessibility access couldn't be verified.")
    _, windows = desk._app_windows(pid, deadline=end)

    def read(element, key):
        return desk._get(element, key, deadline=end)

    standard = [w for w in windows if read(w, "AXRole") == "AXWindow" and read(w, "AXSubrole") == "AXStandardWindow"]
    if len(standard) != 1:
        raise ControlError("Could not identify one standard Studio document window.")
    w = standard[0]
    title = read(w, "AXTitle")
    bounds = desk._box(w, deadline=end)
    if (desk.ax.AXUIElementGetPid(w, None) != (0, pid) or not isinstance(title, str) or not title.strip()
            or not bounds or min(bounds[2:]) <= 0):
        raise ControlError("Studio's document window identity couldn't be verified.")
    title = str(title)
    document = _document(_optional(desk.ax, w, "AXDocument", end))
    modified = title.lstrip().startswith("*") or any(
        _optional(desk.ax, w, key, end) not in (False, None) for key in ("AXEdited", "AXDocumentEdited"))
    flags = (read(w, "AXMain"), read(w, "AXModal"), read(w, "AXMinimized"))
    blocked = len(windows) != 1 or flags != (True, False, False)
    if not blocked:
        sheets = _optional(desk.ax, w, "AXSheets", end)
        if sheets is None:
            # AXSheets is optional. AppKit can expose an attached sheet only as a direct child.
            children = read(w, "AXChildren")
            blocked = children is None or any(read(c, "AXRole") in (None, "AXSheet", "AXWindow") for c in children)
        else:
            blocked = bool(sheets)
    window_id, obscured = _visible_window(desk.quartz, pid, title, bounds)
    if time.monotonic() >= end:
        raise ControlError("Studio's window check timed out.")
    return StudioWindow(title, modified, blocked or obscured, document, window_id), w


def inspect_window(pid: int) -> StudioWindow:
    """Inspect without activating Studio, pressing controls or requesting permissions."""
    try:
        return _inspect(mac_desk.MacDesk(), pid, time.monotonic() + 5)[0]
    except ControlError:
        raise
    except Exception as exc:
        raise ControlError("Studio's document window couldn't be verified.") from exc


def close_window(pid: int, expected: StudioWindow) -> None:
    """Press the verified document's own close control once. The caller checks the result."""
    if expected.modified or expected.blocked or type(expected.window_id) is not int or expected.window_id <= 0:
        raise ControlError("Leave a changed, blocked or unverified Studio window open.")
    try:
        desk = mac_desk.MacDesk()
        end = time.monotonic() + 5
        current, window = _inspect(desk, pid, end)
        if current != expected:
            raise ControlError("Studio's document changed before cleanup.")

        def read(element, key):
            return desk._get(element, key, deadline=end)

        button = read(window, "AXCloseButton")
        if (button is None or desk.ax.AXUIElementGetPid(button, None) != (0, pid)
                or read(button, "AXRole") != "AXButton" or read(button, "AXSubrole") != "AXCloseButton"
                or read(button, "AXWindow") != window or not read(button, "AXEnabled")
                or _optional(desk.ax, button, "AXHidden", end)):
            raise ControlError("Studio's document close button couldn't be verified.")
        fresh, same = _inspect(desk, pid, end)
        if fresh != expected or same != window or read(same, "AXCloseButton") != button:
            raise ControlError("Studio changed before the document could be closed.")
        if desk.ax.AXUIElementSetMessagingTimeout(button, 2.) != 0:
            raise ControlError("Could not set a timeout for the close request.")
        try:
            if desk.ax.AXUIElementPerformAction(button, "AXPress") != 0:
                raise ControlError("Studio didn't confirm the close request. Check the window.")
        finally:
            desk.ax.AXUIElementSetMessagingTimeout(button, 0.)
    except ControlError:
        raise
    except Exception as exc:
        raise ControlError("Could not verify Studio cleanup. Check the window.") from exc
