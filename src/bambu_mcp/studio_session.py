"""One private Studio preview per workspace. Callers hold the cross-client .studio-window lock.

Every preview gets its own Studio process, launched with one private file. Bind the process to that
file and its birth time, then independently verify the document. Never adopt a window solely because
its title looks familiar. An earlier preview can never stop a new one: close it if it is an unchanged
slice, otherwise leave it open beside the new window.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import subprocess
import tempfile
import time
import uuid
from pathlib import Path

from . import mac_desk, slicer, studio_focus, studio_ui, studio_window, workspace as ws
from .control import ControlError
from .debuglog import log as log_mod

LOAD_SECONDS = 90    # Studio shows the file name long before a large file has finished loading.
PROMPT_SECONDS = 5   # A named dialog that stays this long is a question, not a progress window.
STARTUP_SECONDS = 90  # Never launch twice while an earlier request may still be starting.
_log = log_mod.getChild("studio_session")

_CHANGED = "The connector preview changed or could not be verified. Leave it open to save your work, or close it and retry."
_UNCERTAIN = "Studio hasn't shown the requested preview. Check its window and any prompts. No second launch was attempted."


class Question(ControlError):
    """Studio is waiting for an answer that only the user can give."""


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


def _staged(root, relative):
    if not isinstance(relative, str) or not re.fullmatch(r"[0-9a-f]{32}/[^/]+\.3mf", relative):
        raise ControlError(_CHANGED)
    return root / relative


def _path(root, relative):
    path = _staged(root, relative)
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


def _mismatch(window, path) -> str:
    """Why this window can't be used yet. Empty if it shows exactly this unchanged file without obstruction."""
    if studio_ui._document(window.title) != studio_ui._job(path.name) or window.document not in (None, path):
        return "Studio is showing another document."
    if window.modified:
        return "Studio marks the preview as edited."
    if window.blocked:
        return "A dialog or another window covers the preview."
    if not window.window_id:
        return "The preview window isn't visible on this desktop."
    return ""


def _matches(window, path):
    return not _mismatch(window, path)


def _visible():
    import Quartz as q
    return q.CGWindowListCopyWindowInfo(q.kCGWindowListOptionOnScreenOnly, q.kCGNullWindowID) or []


def _dialogs(pid, rows=None) -> list[str]:
    """Titles of the dialogs Studio is showing. Its progress window while loading a file isn't a question."""
    titles = [row.get("kCGWindowName") or "" for row in (_visible() if rows is None else rows)
              if row.get("kCGWindowOwnerPID") == pid and row.get("kCGWindowLayer") == 8 and row.get("kCGWindowAlpha", 1) > 0]
    return [title for title in titles if title.strip() and not re.match(r"loading\b", title.strip(), re.I)]


def _question(pid, title):
    if title == studio_ui.PRESET_TITLE:
        return studio_ui.PresetQuestion(studio_ui.Window(pid, title, 0, 0, 0, 0), None)
    hint = (" It lists the custom filament or printer profiles in this file and asks you to confirm them."
            if title == "Customized Preset" else "")
    return Question(f"Studio is showing {title!r}.{hint} Answer it in Studio, then ask for a new review.")


def _wait(pid, path):
    """Wait for a finished, unobstructed document, not just its title.

    Studio puts the file name in the title bar while its Loading window is still open and may not answer
    Accessibility until it is done. Neither is a changed document. Require two identical readings in a row.
    """
    end = time.monotonic() + LOAD_SECONDS
    previous, prompt, since = None, None, 0.
    reason = "Its window never showed the file name."
    while time.monotonic() < end:
        if _gone(pid):
            raise ControlError("Studio exited during startup. No second launch was attempted.")
        rows = [row for row in _visible() if row.get("kCGWindowOwnerPID") == pid]
        if any(row.get("kCGWindowName") == studio_ui.PRESET_TITLE for row in rows):
            raise _question(pid, studio_ui.PRESET_TITLE)
        titles = _dialogs(pid, rows)
        if titles:
            if titles[0] != prompt:
                prompt, since = titles[0], time.monotonic()
            elif time.monotonic() - since >= PROMPT_SECONDS:
                raise _question(pid, prompt)
        else:
            prompt = None
        # AppKit may still be building the first window. Query Accessibility only once the title is right.
        if any(not row.get("kCGWindowLayer") and studio_ui._document(row.get("kCGWindowName") or "") == studio_ui._job(path.name)
               for row in rows):
            try:
                window = _inspect(pid)
            except ControlError as exc:
                previous, reason = None, str(exc)
            else:
                reason = _mismatch(window, path)
                if not reason and window == previous:
                    return window
                previous = None if reason else window
        _pause()
    raise ControlError(f"Studio didn't finish opening the file within {LOAD_SECONDS} seconds. {reason}".strip())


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


def _start(root, source, running, left=()):
    if running and slicer._reuses_one_window():
        raise ControlError("Studio may be set to one instance. Close it or allow multiple instances before opening a preview.")
    current = _stage(root, source)
    path = _verified(root, current)
    state = dict(launch=current["file"], pid=None, before=[pid for pid, _ in running],
                 window=None, current=None, candidate=current, started=time.time(), left=list(left))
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
    for _ in range(12):  # A tooltip, menu or closing dialog can cover the window for a moment.
        if not window.blocked:
            break
        _pause()
        window = _inspect(pid)
    if window.modified or window.blocked:
        titles = _dialogs(pid)
        if titles:
            raise _question(pid, titles[0])
        raise ControlError("The connector preview has edits or a dialog. Save or resolve it before retrying.")
    if state.get("closing"):
        raise ControlError("Studio has not closed the previous preview. Check that window before retrying.")
    if state["candidate"]:
        _adopt(root, state, state["candidate"], window)
    if (state["window"] != window.window_id or not _matches(window, _verified(root, state["current"]))):
        raise ControlError(_CHANGED)
    return window


def _quit(pid):
    """Ask one process to quit. Studio can still show a question or refuse. Never force it."""
    from AppKit import NSRunningApplication
    app = NSRunningApplication.runningApplicationWithProcessIdentifier_(pid)
    return bool(app and app.terminate())


def _retire(root, state, running) -> bool:
    """Close our own unchanged slice preview. An editable copy may hold the user's work, so it always stays open."""
    window = _current(root, state, running, wake=False)  # also adopts a file that finished loading late
    old = _verified(root, state["current"])
    if not old.name.endswith(".gcode.3mf") or not _matches(window, old):
        return False
    pid = _require_owner(root, state)
    state["closing"] = True
    _save(root, state)
    if not _quit(pid):
        return False
    for _ in range(40):
        if _gone(pid):
            return True
        _pause()
    return False


def _release(root, state, running):
    """Make room for a new preview. Return the files still held by windows that stay open, and a note about them."""
    launch, pid = state["launch"], state["pid"]
    docs = [{**doc, "launch": launch} for doc in (state.get("current"), state.get("candidate")) if doc]
    alive = any(f == str(_staged(root, launch)) for _, f in running)
    fresh = time.time() - state["started"] < STARTUP_SECONDS
    note = ""
    if alive:
        unanswered = _dialogs(pid) if pid and state.get("candidate") else []
        if unanswered:  # A second copy of the same file would only ask the same question again.
            raise _question(pid, unanswered[0])
        try:
            closed = _retire(root, state, running)
        except ControlError as exc:
            _log.info("pid=%s result=left_open reason=%s", pid, exc)
            closed = False
        if not closed:
            note = "An earlier preview is still open in another Studio window. Close it so the old version can't be printed by mistake."
    elif pid is None and fresh:
        raise ControlError("Studio was asked to open a preview moments ago. Wait 90 seconds before a new request.")
    elif pid is not None and state["window"] is None and fresh and _gone(pid):
        raise ControlError("Studio exited before the first preview was confirmed. Wait 90 seconds before a new request.")
    running = slicer.studio_gui_instances()
    launched = {f for _, f in running}
    left = []
    for doc in [*state.get("left", []), *docs]:
        if str(root / doc["launch"]) in launched:
            left.append(doc)
        else:
            _discard(root, doc)
    return running, left, note


def _open(root, source):
    state = _read(root)
    running, left, note = slicer.studio_gui_instances(), [], ""
    if state:
        running, left, note = _release(root, state, running)
    status, detail = _start(root, source, running, left)
    return status, " ".join(filter(None, (detail, note)))


def open_review(source: Path) -> tuple[str, str]:
    began = time.monotonic()
    try:
        status, detail = _open(_root(source), source)
    except studio_ui.PresetQuestion:
        _log.info("file=%s result=preset_question elapsed=%.1fs", source.name, time.monotonic() - began)
        raise
    except Question as exc:
        status, detail = "needs_answer", str(exc)
    except ControlError as exc:
        status, detail = "blocked", str(exc)
    except (KeyError, TypeError, ValueError, OSError, subprocess.SubprocessError) as exc:
        status, detail = "blocked", f"Could not verify the Studio preview ({type(exc).__name__}). Check Studio before retrying."
    _log.log(logging.INFO if status == "opened" else logging.WARNING, "file=%s result=%s elapsed=%.1fs detail=%s",
             source.name, status, time.monotonic() - began, detail)
    return status, detail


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
