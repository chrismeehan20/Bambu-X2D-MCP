"""Read-only permission guidance shared by printer and Studio diagnostics."""
from __future__ import annotations

import ctypes
import os
import re
import sys
from pathlib import Path


def permission_holder() -> str | None:
    """Ask macOS which process is responsible for this server. Never guess from the client or interpreter."""
    if sys.platform != "darwin":
        return None
    try:
        system = ctypes.CDLL(None)
        responsible = system.responsibility_get_pid_responsible_for_pid
        responsible.argtypes, responsible.restype = [ctypes.c_int], ctypes.c_int
        path_of = system.proc_pidpath
        path_of.argtypes, path_of.restype = [ctypes.c_int, ctypes.c_char_p, ctypes.c_uint32], ctypes.c_int
        pid, found = responsible(os.getpid()), ctypes.create_string_buffer(4096)
        if pid > 0 and 0 < path_of(pid, found, len(found)) < len(found) and pid == responsible(os.getpid()):
            path = os.fsdecode(found.value)
            if path.startswith("/") and path.isprintable() and Path(path).name and ".." not in Path(path).parts:
                return path
    except (AttributeError, OSError, ValueError, ctypes.ArgumentError):
        pass
    return None


def _program(holder: str) -> tuple[str, str]:
    app = re.fullmatch(r"(.*/([^/]+)\.app)/Contents/MacOS/[^/]+", holder)
    return (app[2], app[1]) if app else (Path(holder).name, holder)


def preflight(ax, quartz) -> dict:
    """Read only this process's Studio privileges. No captures, Apple Events or requests for permission."""
    def probe(module, name):
        try:
            value = getattr(module, name)()
            return bool(value) if value is not None else None
        except Exception:
            # One missing API shouldn't hide the other result or be reported as a denial.
            return None

    holder = permission_holder()
    accessibility = probe(ax, "AXIsProcessTrusted")
    recording = probe(quartz, "CGPreflightScreenCaptureAccess")
    if accessibility is None or recording is None:
        status = "unavailable"
    else:
        status = "ok" if accessibility and recording else "missing"
    return {"status": status, "owner": _program(holder)[0] if holder else None,
            "accessibility": accessibility, "screen_recording": recording}


def missing(report: dict) -> list[str]:
    """Recommend permission changes only for confirmed denials on a route that needs Studio."""
    out = []
    for key, pane in (("accessibility", "Accessibility"), ("screen_recording", "Screen & System Audio Recording")):
        if report[key] is None:
            out.append(f"Could not check {pane}. Check the connector installation and retry health_check.")
        elif not report[key]:
            message = advice(pane, missing=True)
            if key == "screen_recording":
                message += " After changing this permission, quit and reopen the client so it can read Studio's Send window."
            out.append(message)
    return out


def advice(pane: str, *, missing: bool = False) -> str:
    """Name the responsible program when known. Only a failed native preflight warrants a direct grant request."""
    holder = permission_holder()
    where = f"System Settings > Privacy & Security > {pane}"
    if not holder:
        return (f"Could not identify the program for {where}. Verify the name in the macOS prompt before changing "
                "permissions, then retry health_check from the same client.")
    name, path = _program(holder)
    if pane == "Automation":
        return f"Check System Events under {where} > {name}."
    if not missing:
        return f"Check {name} under {where}."
    # Finder accepts ~/ paths. Avoid sending the account name to the chat.
    home = os.path.expanduser("~/")
    if home != "/" and path.startswith(home):
        path = "~/" + path[len(home):]
    return f"Turn on {name} under {where}. If it isn't listed, click + and add {path}."
