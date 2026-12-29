"""Review a visible BBL preset prompt. Never install software, update firmware or answer follow-up dialogs."""
from __future__ import annotations

import json
import time
from dataclasses import dataclass, replace

from . import preset_dialog, profiles
from .control import ControlError
from .studio_ui import BeforeInput, PRESET_TITLE, Window


@dataclass(frozen=True)
class Review:
    dialog: Window
    document: Window | None
    version: str
    notes: str
    install: tuple[float, float]
    cancel: tuple[float, float]
    labels: tuple[str, ...]


def _version(text):
    if isinstance(text, str) and preset_dialog._VERSION.fullmatch(text):
        return tuple(map(int, text.split(".")))
    return None


def _installed_version():
    """Read the installed BBL manifest only. A staged OTA package proves nothing."""
    path = profiles.STUDIO_DATA / "system" / "BBL.json"
    limit = 4 * 1024 * 1024
    try:
        if path.parent.is_symlink() or path.is_symlink() or not path.is_file():
            return None
        with path.open("rb") as src:
            data = src.read(limit + 1)
        if len(data) <= limit:
            manifest = json.loads(data)
            if isinstance(manifest, dict):
                return _version(manifest.get("version"))
    except (OSError, ValueError, RecursionError):
        pass  # Missing, unreadable or partially written records cannot confirm an install.
    return None


def _windows(desk, pid):
    items = list(desk.windows())
    if not 1 <= len(items) <= 2 or any(w.pid != pid or w.identity is None for w in items):
        raise ControlError("Studio’s update window is missing or ambiguous.")
    dialogs = [w for w in items if w.title == PRESET_TITLE and desk._get(w.identity, "AXSubrole") == "AXDialog"]
    if len(dialogs) != 1:
        raise ControlError("No unique Studio configuration dialog. Leave other questions to the user.")
    dialog = dialogs[0]
    items.remove(dialog)
    if items and desk._get(items[0].identity, "AXSubrole") != "AXStandardWindow":
        raise ControlError("Another Studio prompt is open. Nothing was answered.")
    return dialog, items[0] if items else None


def _labels(desk, dialog):
    children = desk._get(dialog.identity, "AXChildren") or []
    if not 5 <= len(children) <= 6:
        raise ControlError("Unexpected controls on the preset prompt.")
    labels = []
    for child in children:
        role = desk._get(child, "AXRole")
        if role == "AXStaticText":
            labels.append(desk._get(child, "AXValue"))
        elif role != "AXImage":
            raise ControlError("Unrecognized control on the preset prompt.")
    return labels


def inspect(desk, process_id=None, *, previous: Review | None = None):
    """Inspection alone never activates a window. On a decision, recheck after activation."""
    pid = desk.select_preset_process(process_id)
    if pid is None:
        if previous is not None:
            raise ControlError("The reviewed prompt is no longer visible. Nothing was answered.")
        return None, None
    dialog, document = _windows(desk, pid)
    if previous is not None:
        if (dialog, document) != (previous.dialog, previous.document):
            raise ControlError("Studio’s update window was moved or replaced. Inspect it again.")
        desk._front(dialog)
    labels = _labels(desk, dialog)
    picture = desk.picture(dialog)
    data = preset_dialog.recognize(picture, dialog, desk.words(picture), labels)
    if _windows(desk, pid) != (dialog, document) or _labels(desk, dialog) != labels:
        raise ControlError("Studio’s preset question changed. Inspect it again.")
    current = Review(dialog, document, labels=tuple(labels), **data)
    if previous is not None and current != previous:
        raise ControlError("The update or its buttons changed. Inspect it again.")
    return current, picture


def choose(desk, review, action, until, check):
    if action not in ("install", "cancel") or time.monotonic() >= until:
        raise ControlError("Inspect the preset prompt again before choosing Install or Cancel.")
    current, _ = inspect(desk, review.dialog.pid, previous=review)
    point = current.install if action == "install" else current.cancel
    before = _installed_version() if action == "install" else None
    target = _version(current.version)
    check()
    if (_windows(desk, current.dialog.pid) != (current.dialog, current.document)
            or tuple(_labels(desk, current.dialog)) != current.labels):
        raise ControlError("Studio changed during the final preset check. Nothing was clicked.")
    if time.monotonic() >= until:
        raise ControlError("The preset review expired before clicking. Inspect it again.")
    result = {"action": action, "package": "BBL", "version": current.version}
    original = [current.dialog] + ([current.document] if current.document is not None else [])
    document = current.document
    marked = None
    if action == "install" and document and not document.title.startswith("* "):
        # Applying presets can mark the same document edited. Never relax its identity or geometry.
        marked = replace(document, title="* " + document.title)
    closed = False
    try:
        desk.click(current.dialog, *point, deadline=until)
        for _ in range(8):
            desk.pause(.25)
            remaining = desk.windows()
            if not closed and len(remaining) == len(original) and all(w in remaining for w in original):
                if tuple(_labels(desk, current.dialog)) != current.labels:
                    break
                continue
            if document is None or (remaining != [document] and (marked is None or remaining != [marked])):
                break  # A restart, another question or an inaccessible app is inconclusive.
            closed = True
            if action == "cancel":
                return {**result, "status": "cancelled",
                        "next_step": "Studio closed the prompt after Cancel. Retry any interrupted review without a print code."}
            if before and target and before != target and _installed_version() == target:
                return {**result, "status": "installed",
                        "next_step": "Studio’s installed BBL version now matches the review. Run health_check and slice "
                                     "again before a new print review."}
        else:
            if closed and remaining == [document]:
                return {**result, "status": "install_requested",
                        "next_step": "Studio closed the prompt after OK. Verify the installed version in Studio. "
                                     "Run health_check and slice again before a new print review."}
    except BeforeInput:
        raise
    except Exception:
        pass  # A post or a readback can fail after Studio acts. Never click twice.
    return {**result, "status": "not_confirmed",
            "next_step": "The click may have been accepted. Do not repeat it. Inspect Studio for follow-up questions."}
