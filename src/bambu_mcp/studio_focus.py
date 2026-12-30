"""Best-effort focus return after a bounded Studio interaction."""
from __future__ import annotations

import re
import subprocess
import sys
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import Callable


@dataclass
class _Focus:
    studio_pid: int | None = None
    can_wake: Callable[[], bool] | None = None


_interaction: ContextVar[_Focus | None] = ContextVar("studio_interaction", default=None)


def track_preview(pid: int, *, waking: bool = False) -> bool:
    """Track an owned preview even if its load is interrupted before print rehearsal."""
    focus = _interaction.get()
    if focus is None:  # An explicit request to view a document keeps Studio in front.
        return True
    focus.studio_pid = pid
    return not waking or bool(focus.can_wake and focus.can_wake())


def _mac():
    import AppKit
    from . import slicer
    return AppKit, slicer.STUDIO_BUNDLE_ID, slicer.BAMBU


def _front_pid():
    """Query Launch Services directly. NSWorkspace can cache the original app in a stdio server
    without a running AppKit event loop. Never use a cached answer to reactivate an app.
    """
    def query(*args):
        result = subprocess.run(["/usr/bin/lsappinfo", *args], stdin=subprocess.DEVNULL, capture_output=True,
                                text=True, timeout=1, check=True)
        return result.stdout.strip()

    handle = query("front")
    if not re.fullmatch(r"ASN:0x[0-9a-f]+-0x[0-9a-f]+:", handle, re.I):
        return None
    match = re.fullmatch(r'"pid"\s*=\s*([1-9][0-9]*)', query("info", "-only", "pid", handle))
    return int(match[1]) if match and query("front") == handle else None


def _foreground(kit):
    pid = _front_pid()
    if pid:
        return kit.NSRunningApplication.runningApplicationWithProcessIdentifier_(pid)
    return None


def _capture(focus):
    kit, bundle, executable = _mac()
    workspace = kit.NSWorkspace.sharedWorkspace()
    previous = _foreground(kit)
    if (previous is None or previous.processIdentifier() <= 0 or
            previous.bundleIdentifier() == bundle and Path(str(previous.executableURL().path())).resolve() != executable.resolve()):
        return None

    # Also respect an intervening switch if Studio becomes frontmost again.
    activations = []

    def activated(note):
        try:
            activations.append(note.userInfo()[kit.NSWorkspaceApplicationKey])
        except Exception:
            activations.append(None)  # Unknown destination. Leave focus alone.

    center = workspace.notificationCenter()
    observer = center.addObserverForName_object_queue_usingBlock_(
        kit.NSWorkspaceDidActivateApplicationNotification, None, None, activated)

    def can_wake():
        return (previous.isEqual_(_foreground(kit)) and not activations
                and not kit.NSEvent.pressedMouseButtons())

    focus.can_wake = can_wake

    def restore():
        try:
            pid = focus.studio_pid
            if type(pid) is not int or pid <= 0 or pid == previous.processIdentifier():
                return
            current = _foreground(kit)
            if (current is None or current.processIdentifier() != pid or current.bundleIdentifier() != bundle
                    or Path(str(current.executableURL().path())).resolve() != executable.resolve()):
                return
            # NSRunningApplication equality distinguishes separate launches sharing a PID.
            live = kit.NSRunningApplication.runningApplicationWithProcessIdentifier_(previous.processIdentifier())
            if (live is None or not previous.isEqual_(live) or previous.isTerminated() or previous.isHidden()
                    or not previous.isFinishedLaunching()
                    or previous.activationPolicy() == kit.NSApplicationActivationPolicyProhibited):
                return
            if (any(app is None or not current.isEqual_(app) for app in activations)
                    or not current.isEqual_(_foreground(kit)) or kit.NSEvent.pressedMouseButtons()):
                return
            previous.activateWithOptions_(kit.NSApplicationActivateIgnoringOtherApps)
        finally:
            center.removeObserver_(observer)

    return restore


@contextmanager
def return_to_previous_app():
    """Mark studio_pid only after verifying Studio. Restoration cannot change the operation's outcome."""
    focus = _Focus()
    restore = None
    if sys.platform == "darwin":
        with suppress(Exception):
            restore = _capture(focus)
    token = _interaction.set(focus)
    try:
        yield focus
    finally:
        _interaction.reset(token)
        if restore is not None:
            with suppress(Exception):
                restore()
