"""Read Studio windows through Accessibility and Vision. Restrict input to the verified Studio process and window."""
from __future__ import annotations

import ctypes
import os
import queue
import re
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from PIL import Image

from . import slicer, studio_focus
from .control import ControlError
from .studio_ui import BeforeInput, PRESET_TITLE, Target, Window, Word, _document

KEYS = {"print": (5, "command shift"), "escape": (53, "")}
POINT, SIZE = 1, 2  # AXValueType


class _AXTimeout(ControlError):
    """A read timed out. A failed identity check must never trigger activation."""


@dataclass(frozen=True)
class _Button:
    window: Window
    name: str
    element: object
    bounds: tuple[float, float, float, float]


def _option_words(candidate, line: Word, size) -> list[Word]:
    """Split only English print option rows joined by Vision. Never infer positions from string lengths."""
    match = re.fullmatch(r"(?:(Auto Bed Leveling|Flow Dynamics Calibration|Timelapse)\s+)?"
                         r"(?:(Auto)\s+)?(On)(?:\s+(Off))?", line.text, re.I | re.ASCII)
    if not match or not line.text.isascii() or line.confidence < 0.85:
        return [line]
    groups = [i for i, text in enumerate(match.groups(), 1) if text]
    if len(groups) < 2:
        return [line]
    width, height = size
    parts = []
    for i in groups:
        rect, error = candidate.boundingBoxForRange_error_((match.start(i), len(match[i])), None)
        if error is not None or rect is None:
            return [line]
        b = rect.boundingBox()
        word = Word(match[i], b.origin.x * width, (1 - b.origin.y - b.size.height) * height,
                    (b.origin.x + b.size.width) * width, (1 - b.origin.y) * height, line.confidence)
        if (not (line.x0 - 4 <= word.x0 < word.x1 <= line.x1 + 4 and
                 line.y0 - 4 <= word.y0 < word.y1 <= line.y1 + 4)
                or (parts and word.x0 < parts[-1].x1)):
            return [line]
        parts.append(word)
    return parts


def permission_holder() -> str:
    """Path of the program whose privacy switches macOS checks for this process.

    Claude's desktop app starts servers through a helper that makes each one responsible for itself, so the
    switch beside Claude doesn't cover this process. Other clients usually pass on their own permissions.
    Read-only. Falls back to this Python if macOS can't say.
    """
    own = os.path.realpath(sys.executable)
    try:
        system = ctypes.CDLL(None)
        responsible = system.responsibility_get_pid_responsible_for_pid
        responsible.argtypes, responsible.restype = [ctypes.c_int], ctypes.c_int
        path_of = system.proc_pidpath
        path_of.argtypes, path_of.restype = [ctypes.c_int, ctypes.c_char_p, ctypes.c_uint32], ctypes.c_int
        pid, found = responsible(os.getpid()), ctypes.create_string_buffer(4096)
        if pid > 0 and path_of(pid, found, len(found)) > 0:
            return os.fsdecode(found.value) or own
    except (AttributeError, OSError):
        pass
    return own


def _switch_on(pane: str) -> str:
    """Say which entry to turn on. An app is listed by name. A bare program may have to be added by hand."""
    holder = permission_holder()
    where = f"System Settings > Privacy & Security > {pane}"
    app = re.match(r"(.*?/([^/]+)\.app)(?:/|$)", holder)
    if app:
        return f"Turn on {app[2]} under {where}. If it isn't listed, click + and add {app[1]}."
    return (f"Turn on {Path(holder).name} under {where}. That is this connector's own Python, not the app you chat in. If it "
            f"isn't listed, click + and add {holder}.")


class MacDesk:
    def __init__(self, serial: str = "", studio_name: str = ""):
        try:
            import ApplicationServices
            from AppKit import NSRunningApplication
            import Quartz
            import Vision
        except ImportError as e:
            raise ControlError(f"A part for controlling Studio is missing ({e.name}). Run setup.sh again.") from e
        self.ax, self.quartz, self.vision = ApplicationServices, Quartz, Vision
        self.running_app = NSRunningApplication
        # health_check can still ask about permissions before a printer is paired.
        self._target = Target(serial, studio_name) if serial else None

    @property
    def target(self) -> Target:
        if not self._target:
            raise ControlError("Studio control needs the paired X2D serial number.")
        return self._target

    def missing(self, *, request: bool = False) -> list[str]:
        """Inspect permissions without prompting, unless explicitly asked during a control request."""
        out = []
        if not self.ax.AXIsProcessTrusted():
            out.append(_switch_on("Accessibility"))
        allowed = getattr(self.quartz, "CGPreflightScreenCaptureAccess", None)
        if not allowed or not allowed():
            if request and allowed:
                self.quartz.CGRequestScreenCaptureAccess()
            out.append(_switch_on("Screen & System Audio Recording") + " Then quit and reopen the app you chat in. It's needed "
                       "to read Studio's Send window before anything is pressed.")
        return out

    @staticmethod
    def pause(seconds: float) -> None:
        time.sleep(seconds)

    # -------------------------------------------------------------- looking
    def _get(self, element, name: str, *, deadline=None):
        # A cold Studio may miss its first read. One extra read may use the
        # remaining budget. Never repeat an action or set a system-wide timeout.
        set_timeout = getattr(self.ax, "AXUIElementSetMessagingTimeout", None) if deadline is not None else None
        for _ in range(2 if set_timeout else 1):
            if deadline is not None:
                left = deadline - time.monotonic()
                if left <= 0:
                    break
                if set_timeout and set_timeout(element, min(2.0, left)) != 0:
                    raise ControlError("Studio's Accessibility timeout couldn't be set.")
            try:
                error, value = self.ax.AXUIElementCopyAttributeValue(element, name, None)
            finally:
                if set_timeout:
                    set_timeout(element, 0.0)
            if deadline is not None and time.monotonic() >= deadline:
                break
            if error != -25204:  # kAXErrorCannotComplete
                return value if error == 0 else None
        raise _AXTimeout("Studio didn't respond to macOS Accessibility in time. Bring the intended Studio window "
                         "forward and check for prompts.")

    def _box(self, element, *, deadline=None) -> tuple[float, float, float, float] | None:
        place = self._get(element, "AXPosition", deadline=deadline)
        size = self._get(element, "AXSize", deadline=deadline)
        if place is None or size is None:
            return None
        try:
            (_, p), (_, s) = self.ax.AXValueGetValue(place, POINT, None), self.ax.AXValueGetValue(size, SIZE, None)
            return p.x, p.y, s.width, s.height
        except (TypeError, ValueError, AttributeError):
            numbers = [re.search(rf"\b{k}:(-?[\d.]+)", str(v)) for k, v in (("x", place), ("y", place), ("w", size), ("h", size))]
            return tuple(float(n[1]) for n in numbers) if all(numbers) else None

    def _studio_pids(self) -> list[int]:
        pids = []
        for running in self.running_app.runningApplicationsWithBundleIdentifier_(slicer.STUDIO_BUNDLE_ID):
            pid, executable = int(running.processIdentifier()), running.executableURL()
            if (pid <= 0 or running.bundleIdentifier() != slicer.STUDIO_BUNDLE_ID or executable is None
                    or Path(str(executable.path())).resolve() != slicer.BAMBU.resolve()):
                raise ControlError("Studio's application identity couldn't be verified.")
            pids.append(pid)
        return pids

    def health_pids(self, running) -> list[int]:
        """Prefer visible clean documents, in front-to-back order. Never use this hint to route input."""
        eligible = set(self._studio_pids()).intersection(running)
        q = self.quartz
        options = q.kCGWindowListOptionOnScreenOnly | q.kCGWindowListExcludeDesktopElements
        rows = q.CGWindowListCopyWindowInfo(options, q.kCGNullWindowID) or []
        docs, modal = {}, set()
        for row in rows:
            pid = row.get("kCGWindowOwnerPID")
            if pid not in eligible or row.get("kCGWindowAlpha", 1) <= 0:
                continue
            if row.get("kCGWindowLayer") == 8:
                modal.add(pid)
            elif not row.get("kCGWindowLayer"):
                title = row.get("kCGWindowName") or ""
                docs.setdefault(pid, not title or title.startswith("*"))
        return sorted((pid for pid in docs if pid not in modal), key=docs.get)

    def _app_windows(self, pid, *, deadline):
        app = self.ax.AXUIElementCreateApplication(pid)
        if self._get(app, "AXRole", deadline=deadline) != "AXApplication":
            raise ControlError("Studio's Accessibility identity couldn't be verified.")
        windows = self._get(app, "AXWindows", deadline=deadline)
        if windows is None:
            raise ControlError("Studio's windows couldn't be read.")
        return app, list(windows)

    def open_project_menu(self, pid: int, *, deadline=None) -> tuple[int, bool]:
        """Inspect one verified process directly when System Events cannot see its windows."""
        end = time.monotonic() + 3 if deadline is None else deadline
        if not self.ax.AXIsProcessTrusted() or self._studio_pids().count(pid) != 1:
            return 0, False
        app, windows = self._app_windows(pid, deadline=end)
        if not windows:
            return 0, False

        def read(element, name):
            return self._get(element, name, deadline=end)

        def child(parent, role, titles=()):
            if parent is None:
                return None
            children = read(parent, "AXChildren") or []
            if len(children) > 100:
                return None
            matches = []
            for item in children:
                if read(item, "AXRole") == role and (not titles or read(item, "AXTitle") in titles):
                    matches.append(item)
            return matches[0] if len(matches) == 1 else None

        bar = read(app, "AXMenuBar")
        file_item = child(bar, "AXMenuBarItem", ("File",))
        menu = child(file_item, "AXMenu")
        command = child(menu, "AXMenuItem", slicer.OPEN_PROJECT_TITLES)
        enabled = command is not None and bool(read(command, "AXEnabled"))
        return len(windows), enabled and time.monotonic() < end

    def bind_document(self, title: str):
        """Scope subsequent AX reads to the unique, visible review document's process.

        Background Studio instances and CLI slicers may not service AX requests.
        Still check every window and sheet of the target process before input.
        """
        self._review_title = title

    def prefer_job_document(self, title: str):
        """Narrow a multi-window session only if a unique document matches the running job.

        A title helps find the window. The printer and active job must still be
        independently verified on Device, with the title bar excluded.
        """
        if not title or getattr(self, "_review_title", ""):
            return
        self.bind_document(title)
        if not self._document_pids(self._studio_pids()):
            self._review_title = ""

    def _visible_document_pids(self, pids, title):
        q = self.quartz
        options = q.kCGWindowListOptionOnScreenOnly | q.kCGWindowListExcludeDesktopElements
        # Quartz bridges PIDs as OC_PythonLong. Store ordinary ints for strict
        # focus checks, matching the type returned by _studio_pids().
        return [int(row["kCGWindowOwnerPID"]) for row in q.CGWindowListCopyWindowInfo(options, q.kCGNullWindowID) or []
                if row.get("kCGWindowOwnerPID") in pids and not row.get("kCGWindowLayer")
                and _document(row.get("kCGWindowName") or "") == title]

    def shows_document(self, pid: int, title: str) -> bool:
        """Check a launch candidate without binding subsequent window reads to it."""
        return bool(title) and self._visible_document_pids(self._studio_pids(), title) == [pid]

    def _document_pids(self, pids):
        title = getattr(self, "_review_title", "")
        if not title:
            return pids
        hits = self._visible_document_pids(pids, title)
        if len(hits) > 1:
            raise ControlError("More than one Studio window has the reviewed name.")
        return hits

    def select_preset_process(self, pid: int | None) -> int | None:
        """Narrow reads to one visible Studio configuration dialog, never an arbitrary window."""
        q = self.quartz
        pids = self._studio_pids()
        options = q.kCGWindowListOptionOnScreenOnly | q.kCGWindowListExcludeDesktopElements
        hits = [int(row["kCGWindowOwnerPID"]) for row in q.CGWindowListCopyWindowInfo(options, q.kCGNullWindowID) or []
                if row.get("kCGWindowOwnerPID") in pids and row.get("kCGWindowName") == PRESET_TITLE
                and (pid is None or row["kCGWindowOwnerPID"] == pid)]
        if len(hits) > 1:
            raise ControlError("More than one Studio preset prompt is visible. Identify the blocked Studio process first.")
        self._preset_pid = hits[0] if hits else None
        return self._preset_pid

    def action_windows(self, expected_pid=None) -> list[Window]:
        """A background Studio may stop answering AX until activated. Only at the start
        of an action on a uniquely named job, wake it once and repeat the read from scratch.
        """
        try:
            return self.windows()
        except _AXTimeout:
            focus = getattr(self, "_restore", None)
            if not focus or not focus.can_wake or not getattr(self, "_review_title", ""):
                raise
            pid = focus.studio_pid
            if (not pid or expected_pid not in (None, pid) or
                    self._document_pids(self._studio_pids()) != [pid]):
                raise
            app = self.running_app.runningApplicationWithProcessIdentifier_(pid)
            if (not app or app.bundleIdentifier() != slicer.STUDIO_BUNDLE_ID or not app.executableURL()
                    or Path(str(app.executableURL().path())).resolve() != slicer.BAMBU.resolve()
                    or app.isHidden() or app.isTerminated() or not focus.can_wake()):
                raise
            focus.can_wake = None
            if not app.activateWithOptions_(2):
                raise
            # Activation is asynchronous. No AX object from the failed attempt is used.
            self.pause(0.5)
            observed = self.windows()
            if not observed or any(w.pid != pid for w in observed) or app.isTerminated() or studio_focus._front_pid() != pid:
                raise ControlError("Studio's job window changed or did not come to the front.")
            return observed

    def windows(self) -> list[Window]:
        deadline = time.monotonic() + 6
        out = []
        pids = self._document_pids(self._studio_pids())
        if (getattr(self, "_restore", None) and self._restore.studio_pid is None
                and getattr(self, "_review_title", "") and len(pids) == 1):
            # Studio can activate its own window on open, including before a preset prompt.
            self._restore.studio_pid = pids[0]
        for pid in pids:
            if getattr(self, "_preset_pid", None) not in (None, pid):
                continue
            _, elements = self._app_windows(pid, deadline=deadline)
            for window in elements.copy():
                for sheet in self._get(window, "AXSheets", deadline=deadline) or []:
                    if sheet not in elements:
                        elements.append(sheet)
            for element in elements:
                box = self._box(element, deadline=deadline)
                if not box or min(box[2:]) <= 0:
                    raise ControlError("Studio has a window whose bounds couldn't be verified.")
                out.append(Window(pid, str(self._get(element, "AXTitle", deadline=deadline) or ""), *box, element))
        return out

    def _check(self, window: Window) -> None:
        if window.identity is None or self.windows().count(window) != 1:
            raise ControlError("Studio's window moved, closed or was replaced.")

    def _focused(self, window: Window) -> bool:
        app = self.ax.AXUIElementCreateApplication(window.pid)
        return self._get(app, "AXFrontmost") and self._get(app, "AXFocusedWindow") == window.identity

    @contextmanager
    def return_focus(self):
        with studio_focus.return_to_previous_app() as focus:
            self._restore = focus
            try:
                yield
            finally:
                self._restore = None

    def _front(self, window: Window) -> None:
        """Raise this exact window. Do this before checking its contents, never after deciding where to click."""
        self._check(window)
        if getattr(self, "_restore", None) is not None:
            self._restore.studio_pid = window.pid
        if self._focused(window):
            return
        running = self.running_app.runningApplicationWithProcessIdentifier_(window.pid)
        if running is None or running.bundleIdentifier() != slicer.STUDIO_BUNDLE_ID:
            raise ControlError("Studio's process changed before activation.")
        running.activateWithOptions_(2)  # NSApplicationActivateIgnoringOtherApps, scoped to this PID
        app = self.ax.AXUIElementCreateApplication(window.pid)
        self.ax.AXUIElementSetAttributeValue(app, "AXFrontmost", True)
        self.ax.AXUIElementPerformAction(window.identity, "AXRaise")
        for _ in range(10):
            time.sleep(0.2)
            self._check(window)
            if self._focused(window):
                return
        raise ControlError("Studio couldn't be brought to the front. Check for other windows or prompts.")

    def _window_id(self, window: Window, point=None) -> int:
        """Require a unique on-screen window, with no other window above the click point."""
        self._check(window)
        options = self.quartz.kCGWindowListOptionOnScreenOnly | self.quartz.kCGWindowListExcludeDesktopElements
        matches, first = [], None
        for row in self.quartz.CGWindowListCopyWindowInfo(options, self.quartz.kCGNullWindowID) or []:
            b = row["kCGWindowBounds"]
            if point and first is None and row.get("kCGWindowAlpha", 1) > 0:
                if b["X"] <= point[0] < b["X"] + b["Width"] and b["Y"] <= point[1] < b["Y"] + b["Height"]:
                    first = int(row["kCGWindowNumber"])
            if row.get("kCGWindowOwnerPID") != window.pid:
                continue
            # wxWidgets uses NSModalPanelWindowLevel (8) for Studio's dialogs.
            # Never match a floating panel to a normal document or an unrelated overlay.
            layer = row.get("kCGWindowLayer", 0)
            if layer and (layer != 8 or self._get(window.identity, "AXSubrole") not in {"AXDialog", "AXSystemDialog"}):
                continue
            off = abs(b["X"] - window.x) + abs(b["Y"] - window.y) + abs(b["Width"] - window.w) + abs(b["Height"] - window.h)
            if off <= 4 and (not row.get("kCGWindowName") or row["kCGWindowName"] == window.title):
                matches.append(int(row["kCGWindowNumber"]))
        if len(matches) != 1 or (point and first != matches[0]):
            raise ControlError(f"Studio's window {window.title!r} is ambiguous or obscured.")
        return matches[0]

    def picture(self, window: Window) -> Image.Image:
        wid = self._window_id(window)
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "window.png"
            try:
                subprocess.run(["/usr/sbin/screencapture", "-x", "-o", f"-l{wid}", str(path)], check=True, timeout=10)
                with Image.open(path, formats=["PNG"]) as im:
                    picture = im.convert("RGB")
            except subprocess.TimeoutExpired as exc:
                raise ControlError("macOS timed out reading Studio's window.") from exc
            except (OSError, subprocess.CalledProcessError) as exc:
                raise ControlError("macOS couldn't read Studio's window. Check Screen Recording permission.") from exc
            if self._window_id(window) != wid:
                raise ControlError("Studio's window changed during capture.")
            return picture

    def words(self, picture: Image.Image) -> list[Word]:
        """Bound the synchronous Vision request. The worker only sees the captured image and cannot post events."""
        result = queue.Queue(maxsize=1)

        def recognize():
            try:
                import objc
                with objc.autorelease_pool():
                    result.put(self._recognize(picture))
            except Exception as exc:
                result.put(exc)

        threading.Thread(target=recognize, daemon=True).start()
        try:
            value = result.get(timeout=15)
        except queue.Empty as exc:
            raise ControlError("macOS took too long to recognize Studio's text.") from exc
        if isinstance(value, Exception):
            raise ControlError(f"macOS couldn't read Studio's text ({value}).") from value
        return value

    def _recognize(self, picture: Image.Image) -> list[Word]:
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "window.png"
            picture.save(path)
            request = self.vision.VNRecognizeTextRequest.alloc().init()
            request.setRecognitionLevel_(0)  # accurate
            request.setUsesLanguageCorrection_(False)
            handler = self.vision.VNImageRequestHandler.alloc().initWithURL_options_(_file_url(path), {})
            done, error = handler.performRequests_error_([request], None)
            if not done:
                raise ControlError(f"macOS couldn't read the text in Studio's window ({error}).")
            out = []
            for seen in request.results() or []:
                best = seen.topCandidates_(1)
                if not best:
                    continue
                b = seen.boundingBox()  # fractions, measured from the bottom left
                w, h = picture.size
                line = Word(str(best[0].string()), b.origin.x * w, (1 - b.origin.y - b.size.height) * h,
                            (b.origin.x + b.size.width) * w, (1 - b.origin.y) * h, float(best[0].confidence()))
                out.extend(_option_words(best[0], line, picture.size))
            return out

    def button(self, window: Window, name: str) -> _Button | None:
        """Only a unique, visible, enabled button. Retain its bounds and handle for the check before AXPress."""
        self._front(window)
        todo, matches, count = [window.identity], [], 0
        end = time.monotonic() + 6
        while todo:
            if count >= 4000 or time.monotonic() >= end:
                raise ControlError("Studio's buttons couldn't be checked in time.")
            element = todo.pop()
            count += 1
            if self._get(element, "AXRole") == "AXButton" and self._get(element, "AXEnabled"):
                labels = [self._get(element, key) for key in ("AXTitle", "AXDescription", "AXHelp")]
                if name in labels and not self._get(element, "AXHidden"):
                    if any(label in ("Pause", "Resume", "Stop") and label != name for label in labels):
                        raise ControlError("Studio shows conflicting labels on a print control.")
                    box = self._box(element)
                    if box and min(box[2:]) > 0:
                        x, y = box[0] + box[2] / 2 - window.x, box[1] + box[3] / 2 - window.y
                        if 0 < x < window.w and 0 < y < window.h:
                            matches.append(_Button(window, name, element, box))
            todo.extend(self._get(element, "AXChildren") or [])
        if len(matches) > 1:
            raise ControlError(f"Studio shows multiple enabled {name} buttons.")
        return matches[0] if matches else None

    # -------------------------------------------------------------- pressing
    def press(self, button: _Button) -> None:
        self._guard(button.window)
        labels = [self._get(button.element, key) for key in ("AXTitle", "AXDescription", "AXHelp")]
        if (button.name not in labels or not self._get(button.element, "AXEnabled")
                or self._get(button.element, "AXHidden") or self._box(button.element) != button.bounds):
            raise ControlError("Studio's button changed.")
        if self.ax.AXUIElementPerformAction(button.element, "AXPress") != 0:
            raise ControlError("Studio's button didn't react.")

    def _guard(self, window: Window) -> None:
        if self._target is None:
            raise ControlError("Pair a printer before controlling Studio.")
        self._check(window)
        if not self._focused(window):
            raise ControlError("Studio lost focus. Check for other windows or prompts.")

    def keys(self, window: Window, name: str) -> None:
        q, (code, extra) = self.quartz, KEYS[name]
        flags = (q.kCGEventFlagMaskCommand if "command" in extra else 0) | (q.kCGEventFlagMaskShift if "shift" in extra else 0)
        if name == "print":
            self._front(window)
        self._guard(window)
        for down in (True, False):
            event = q.CGEventCreateKeyboardEvent(None, code, down)
            q.CGEventSetFlags(event, flags)
            q.CGEventPostToPid(window.pid, event)

    def click(self, window: Window, x: float, y: float, *, deadline: float | None = None) -> None:
        """Click one verified control. Studio's custom wx controls ignore PID-only mouse events.

        Recheck the topmost window after hover and immediately before posting the pair.
        If the user moves the pointer, leave it alone. Never retry a post.
        """
        q = self.quartz
        previous = None
        attempted = False

        def idle():
            if any(q.CGEventSourceButtonState(q.kCGEventSourceStateCombinedSessionState, i) for i in range(3)):
                raise ControlError("Release the mouse buttons before controlling Studio.")

        def at_point():
            p = q.CGEventGetLocation(q.CGEventCreate(None))
            return abs(p.x - point[0]) <= 1 and abs(p.y - point[1]) <= 1

        try:
            if not (0 < x < window.w and 0 < y < window.h):
                raise ControlError("The requested button lies outside Studio's window.")
            point = (window.x + float(x), window.y + float(y))
            wid = self._window_id(window, point)
            self._guard(window)
            idle()
            events = []
            for kind in (q.kCGEventMouseMoved, q.kCGEventLeftMouseDown, q.kCGEventLeftMouseUp):
                event = q.CGEventCreateMouseEvent(None, kind, point, q.kCGMouseButtonLeft)
                if event is None:
                    raise ControlError("macOS couldn't prepare the click.")
                q.CGEventSetFlags(event, 0)
                if kind != q.kCGEventMouseMoved:
                    q.CGEventSetIntegerValueField(event, q.kCGMouseEventClickState, 1)
                events.append(event)
            previous = q.CGEventGetLocation(q.CGEventCreate(None))
            q.CGEventPost(q.kCGSessionEventTap, events[0])
            time.sleep(.08)
            self._guard(window)
            idle()
            if self._window_id(window, point) != wid or not at_point():
                raise ControlError("Studio's window or the pointer changed before the click.")
            # Accessibility reads and the hover delay can outlive a valid approval.
            if deadline is not None and time.monotonic() >= deadline:
                raise ControlError("The Studio check timed out or the confirmation expired. Review it again.")
            attempted = True
            q.CGEventPost(q.kCGSessionEventTap, events[1])
            q.CGEventPost(q.kCGSessionEventTap, events[2])
        except Exception as exc:
            if attempted:
                raise
            raise BeforeInput(str(exc)) from exc
        finally:
            if previous is not None:
                try:
                    time.sleep(.1)
                    idle()
                    if at_point():
                        q.CGWarpMouseCursorPosition(previous)
                except Exception:
                    pass  # Pointer restoration is best effort and never determines whether a click was sent.


def _file_url(path: Path):
    from Foundation import NSURL
    return NSURL.fileURLWithPath_(str(path))
