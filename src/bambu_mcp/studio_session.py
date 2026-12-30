"""One private Studio preview per workspace. Callers hold the cross-client .studio-window lock.

Studio retains its original command line when a second document replaces the first.
Bind the process to its unique launch file and birth time, then independently verify
the current document. Never adopt a window solely because its title looks familiar.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import tempfile
import time
import uuid
from pathlib import Path

from . import mac_desk, slicer, studio_focus, studio_ui, studio_window, workspace as ws
from .control import ControlError

_CHANGED = "The connector preview changed or could not be verified. Leave it open to save your work, or close it and retry."
_UNCERTAIN = "The previous Studio open is unconfirmed. Check the preview window and any prompts. No additional window was requested."


def _root(source: Path) -> Path:
    if source.parent.name == "review":
        workspace = source.parents[2]
    elif source.parent.name == ".sliced-files":
        workspace = source.parents[1]
    else:
        raise ControlError("Expected a private review copy.")
    key = hashlib.sha256(os.fsencode(workspace.resolve())).hexdigest()
    folder = Path.home() / "Library/Application Support"
    for name in ("Bambu X2D MCP", "Previews", key):
        folder = ws.private_dir(folder / name)
        attrs = folder.stat()
        if attrs.st_uid != os.getuid() or attrs.st_mode & 0o077:
            raise ControlError("Studio preview storage must be private to this user.")
    return folder


def _save(root, record):
    with tempfile.TemporaryDirectory(dir=root) as temp:
        tmp = Path(temp) / "state"
        tmp.write_text(json.dumps(record, allow_nan=False))
        tmp.chmod(0o600)
        tmp.replace(root / "window.json")


def _read(root):
    path = root / "window.json"
    if path.is_symlink():
        raise ControlError(_CHANGED)
    try:
        state = json.loads(path.read_text())
    except FileNotFoundError:
        return None
    if not isinstance(state, dict) or not state:
        raise ControlError(_CHANGED)
    return state


def _stage(root, source):
    # Never pass a protected Documents path to a separately launched Studio.
    if source.is_symlink() or not source.is_file() or not source.name.endswith(".3mf"):
        raise ControlError("Invalid Studio review file.")
    digest = ws.digest(source)
    folder = root / uuid.uuid4().hex
    folder.mkdir(mode=0o700)
    target = folder / source.name
    ws.atomic_copy(source, target)
    if ws.digest(target) != digest:
        raise ControlError("Studio's preview changed during copying.")
    return {"file": str(target.relative_to(root)), "sha256": digest, "source": str(source)}


def _path(root, relative):
    if not isinstance(relative, str) or not re.fullmatch(r"[0-9a-f]{32}/[^/]+\.3mf", relative):
        raise ControlError(_CHANGED)
    path = root / relative
    if path.is_symlink() or path.parent.is_symlink():
        raise ControlError(_CHANGED)
    return path


def _verified(root, doc):
    path = _path(root, doc["file"])
    if not path.is_file() or ws.digest(path) != doc["sha256"]:
        raise ControlError(_CHANGED)
    return path


def _discard(root, doc):
    # Only an unchanged, superseded staging copy. Original project/review files stay intact.
    try:
        path = _verified(root, doc)
        path.unlink()
        path.parent.rmdir()
    except (ControlError, OSError):
        pass


def _birth(pid):
    from AppKit import NSRunningApplication
    app = NSRunningApplication.runningApplicationWithProcessIdentifier_(pid)
    if (not app or app.isTerminated() or app.bundleIdentifier() != slicer.STUDIO_BUNDLE_ID or not app.executableURL()
            or Path(app.executableURL().path()).resolve() != slicer.BAMBU.resolve() or not app.launchDate()):
        raise ControlError(_CHANGED)
    return float(app.launchDate().timeIntervalSince1970())


def _pause():
    time.sleep(.25)


def _gone(pid):
    """A missing row in ps alone is insufficient evidence for opening a replacement."""
    if type(pid) is not int or pid <= 0:
        return False
    try:
        os.kill(pid, 0)  # Existence check only. No signal is sent.
    except ProcessLookupError:
        return True
    return False


def _launch(path):
    # One request only. Use an explicit argv, so an existing personal instance
    # never receives an Open Documents event and the new process is identifiable.
    missing = mac_desk.MacDesk().missing()
    if missing:
        raise ControlError(" ".join(missing))
    subprocess.run(["/usr/bin/open", "-n", "-a", str(slicer.STUDIO_APP), "--args", str(path)],
                   check=True, timeout=20, stdin=subprocess.DEVNULL)


def _inspect(pid):
    return studio_window.inspect_window(pid)


def _load(pid, path, expected_title):
    return slicer._load_in_running_studio(pid, path, expected_title)


def _matches(window, path):
    return (not window.modified and not window.blocked and bool(window.window_id)
            and window.document in (None, path)
            and studio_ui._document(window.title) == studio_ui._job(path.name))


def _visible():
    import Quartz as q
    return q.CGWindowListCopyWindowInfo(q.kCGWindowListOptionOnScreenOnly, q.kCGNullWindowID) or []


def _wait(pid, path):
    end = time.monotonic() + 25
    while time.monotonic() < end:
        if _gone(pid):
            raise ControlError("Studio exited during startup. No second launch was attempted.")
        # A process can exist well before AppKit has finished constructing its first window.
        # Wait for the actual title before querying Studio's Accessibility hierarchy.
        for row in _visible():
            if row.get("kCGWindowOwnerPID") != pid:
                continue
            title = row.get("kCGWindowName") or ""
            if title == studio_ui.PRESET_TITLE:
                raise studio_ui.PresetQuestion(studio_ui.Window(pid, title, 0, 0, 0, 0), None)
            if not row.get("kCGWindowLayer") and studio_ui._document(title) == studio_ui._job(path.name):
                return _inspect(pid)
        _pause()
    raise ControlError(_UNCERTAIN)


def _owner(root, record, running):
    launch = _path(root, record["launch"])
    matches = [p for p, f in running if f == str(launch)]
    pid = record["pid"]
    if pid is None:
        if len(matches) != 1 or matches[0] in record["before"]:
            raise ControlError(_UNCERTAIN)
        pid = matches[0]
        birth = _birth(pid)
        if abs(birth - record["started"]) > 60:
            raise ControlError(_CHANGED)
        record.update(pid=pid, birth=birth)
        _save(root, record)
    if type(pid) is not int or pid <= 0 or matches != [pid] or _birth(pid) != record["birth"]:
        raise ControlError(_CHANGED)
    return pid


def _require_owner(root, record):
    return _owner(root, record, slicer.studio_gui_instances())


def _adopt(root, record, current, window):
    path = _verified(root, current)
    if not _matches(window, path) or record["window"] not in (None, window.window_id):
        raise ControlError(_CHANGED)
    _require_owner(root, record)
    old = record.get("current")
    record.update(current=current, candidate=None, window=window.window_id)
    _save(root, record)
    if old and old != current:
        _discard(root, old)


def _start(root, source, running):
    if running and slicer._reuses_one_window():
        raise ControlError("Studio may be set to one instance. Close it or allow multiple instances before opening a preview.")
    current = _stage(root, source)
    path = _verified(root, current)
    state = dict(launch=current["file"], pid=None, before=[pid for pid, _ in running],
                 window=None, current=None, candidate=current, started=time.time())
    _save(root, state)  # Persist intent even if the server dies in open(1).
    try:
        _launch(path)
    except (OSError, ControlError):
        (root / "window.json").unlink()
        _discard(root, current)
        raise
    except subprocess.CalledProcessError:
        # A rejected launch can be diagnosed without handing the file to a different Studio.
        raise ControlError("Studio could not be started. Check the installation and any pending macOS prompt.") from None
    for _ in range(60):
        observed = slicer.studio_gui_instances()
        if any(f == str(path) for _, f in observed):
            pid = _owner(root, state, observed)
            studio_focus.track_preview(pid)
            _adopt(root, state, current, _wait(pid, path))
            return "opened", "Opened a dedicated connector preview."
        _pause()
    raise ControlError(_UNCERTAIN)


def _current(root, state, running, *, wake=True):
    pid = _owner(root, state, running)
    try:
        window = _inspect(pid)
    except mac_desk._AXTimeout:
        # Wake only our own previously confirmed preview, never a guessed document.
        if not wake or not state["current"] or state.get("candidate"):
            raise
        path = _verified(root, state["current"])
        desk = mac_desk.MacDesk()
        if not desk.shows_document(pid, studio_ui._job(path.name)):
            raise
        _require_owner(root, state)
        app = desk.running_app.runningApplicationWithProcessIdentifier_(pid)
        if (not app or app.isHidden() or not studio_focus.track_preview(pid, waking=True)
                or not app.activateWithOptions_(2)):
            raise
        time.sleep(.5)
        window = _inspect(pid)
    if window.modified or window.blocked:
        raise ControlError("The connector preview has edits or a dialog. Save or resolve it before retrying.")
    if state.get("closing"):
        raise ControlError("Studio has not closed the previous preview. Check that window before retrying.")
    if state["candidate"]:
        _adopt(root, state, state["candidate"], window)
    if (state["window"] != window.window_id or not _matches(window, _verified(root, state["current"]))):
        raise ControlError(_CHANGED)
    return window


def _retire(root, record, window):
    """Only after a definite disabled-menu result. Never close on an uncertain file open."""
    pid = _require_owner(root, record)
    old = _verified(root, record["current"])
    if not old.name.endswith(".gcode.3mf") or not _matches(window, old) or record["window"] != window.window_id:
        raise ControlError(_CHANGED)
    record["closing"] = True
    _save(root, record)
    studio_window.close_window(pid, window)
    for _ in range(40):
        running = slicer.studio_gui_instances()
        if _gone(pid) and not any(p == pid or f == str(_path(root, record["launch"])) for p, f in running):
            return running
        _pause()
    raise ControlError("Studio has not confirmed closing its old preview. No replacement was launched.")


def _open(root, source):
    state = _read(root)
    running = slicer.studio_gui_instances()
    owned = [p for p, f in running if f and Path(f).is_relative_to(root)]
    if len(owned) > 1 or (owned and not state):
        raise ControlError(_UNCERTAIN)
    if state and not owned:
        if state["pid"] is None:
            if running or time.time() - state["started"] < 90:
                raise ControlError(_UNCERTAIN)
        elif any(p == state["pid"] for p, _ in running) or not _gone(state["pid"]):
            raise ControlError(_CHANGED)
        elif state["window"] is None and time.time() - state["started"] < 90:
            raise ControlError("Studio exited before the first preview was confirmed. Wait 90 seconds before a new request.")
        for obsolete in (state["current"], state["candidate"]):
            if obsolete:
                _discard(root, obsolete)
        (root / "window.json").unlink()
        state = None
    if not state:
        return _start(root, source, running)

    window = _current(root, state, running)
    pid = state["pid"]
    studio_focus.track_preview(pid)
    candidate = _stage(root, source)
    target = _verified(root, candidate)
    state["candidate"] = candidate
    _save(root, state)
    _require_owner(root, state)
    outcome = _load(pid, target, window.title)
    status, _, detail = outcome.partition(":")
    if status == "loaded":
        _adopt(root, state, candidate, _wait(pid, target))
        return "loaded", "Reused the verified connector preview."
    if status == "blocked":
        # Blocked is a definite pre-handoff refusal. Errors after input stay pending.
        state["candidate"] = None
        _save(root, state)
        _discard(root, candidate)
        if detail == "The Open Project menu is disabled" and not slicer._reuses_one_window():
            running = _retire(root, state, window)
            _discard(root, state["current"])
            return _start(root, source, running)
    if status == "needs_answer":
        return status, detail.strip()
    raise ControlError((detail.strip() or "Studio did not confirm the new preview.") + " No extra window was opened.")


def open_review(source: Path) -> tuple[str, str]:
    try:
        return _open(_root(source), source)
    except studio_ui.PresetQuestion:
        raise
    except ControlError as exc:
        return "blocked", str(exc)
    except (KeyError, TypeError, ValueError, OSError, subprocess.SubprocessError) as exc:
        return "blocked", f"Could not verify the Studio preview ({type(exc).__name__}). Check Studio before retrying."


def verify_copy(source: Path, pid: int | None, digest: str, *, inspect=False) -> int:
    """Check the staged file as well as the workspace snapshot, including just before Send."""
    root = _root(source)
    state = _read(root)
    if (not state or state.get("candidate") or state.get("closing") or pid not in (None, state["pid"])
            or state["current"]["source"] != str(source) or state["current"]["sha256"] != digest):
        raise ControlError(_CHANGED)
    if inspect:
        _current(root, state, slicer.studio_gui_instances())
    _verified(root, state["current"])
    return _require_owner(root, state)


def resume_candidates(source: Path):
    """Use the actual verified preview after reusing a process whose argv still names the first file."""
    root = _root(source)
    state = _read(root)
    if not state or state.get("closing"):
        return []
    try:
        _current(root, state, slicer.studio_gui_instances(), wake=False)
    except ControlError:
        return []
    return [(state["pid"], state["current"]["source"])]
