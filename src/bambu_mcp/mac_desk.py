"""Read Studio windows through Accessibility and Vision. Restrict input to the verified Studio process and window."""
from __future__ import annotations

import queue
import re
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path

from PIL import Image

from . import slicer
from .control import ControlError
from .studio_ui import Target, Window, Word

KEYS = {"print": (5, "command shift"), "escape": (53, "")}
POINT, SIZE = 1, 2  # AXValueType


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
            out.append("Turn on this app under System Settings > Privacy & Security > Accessibility.")
        allowed = getattr(self.quartz, "CGPreflightScreenCaptureAccess", None)
        if not allowed or not allowed():
            if request and allowed:
                self.quartz.CGRequestScreenCaptureAccess()
            out.append("Turn on this app under System Settings > Privacy & Security > Screen & System Audio Recording, then quit "
                       "and reopen it. It's needed to read Studio's Send window before anything is pressed.")
        return out

    @staticmethod
    def pause(seconds: float) -> None:
        time.sleep(seconds)

    # -------------------------------------------------------------- looking
    def _get(self, element, name: str):
        error, value = self.ax.AXUIElementCopyAttributeValue(element, name, None)
        if error == -25204:  # kAXErrorCannotComplete
            raise ControlError("Studio didn't respond to macOS Accessibility in time.")
        return value if error == 0 else None

    def _box(self, element) -> tuple[float, float, float, float] | None:
        place, size = self._get(element, "AXPosition"), self._get(element, "AXSize")
        if place is None or size is None:
            return None
        try:
            (_, p), (_, s) = self.ax.AXValueGetValue(place, POINT, None), self.ax.AXValueGetValue(size, SIZE, None)
            return p.x, p.y, s.width, s.height
        except (TypeError, ValueError, AttributeError):
            numbers = [re.search(rf"\b{k}:(-?[\d.]+)", str(v)) for k, v in (("x", place), ("y", place), ("w", size), ("h", size))]
            return tuple(float(n[1]) for n in numbers) if all(numbers) else None

    def windows(self) -> list[Window]:
        out = []
        for running in self.running_app.runningApplicationsWithBundleIdentifier_(slicer.STUDIO_BUNDLE_ID):
            pid, executable = int(running.processIdentifier()), running.executableURL()
            if (pid <= 0 or running.bundleIdentifier() != slicer.STUDIO_BUNDLE_ID or executable is None
                    or Path(str(executable.path())).resolve() != slicer.BAMBU.resolve()):
                raise ControlError("Studio's application identity couldn't be verified.")
            app = self.ax.AXUIElementCreateApplication(pid)
            elements = list(self._get(app, "AXWindows") or [])
            for window in elements.copy():
                for sheet in self._get(window, "AXSheets") or []:
                    if sheet not in elements:
                        elements.append(sheet)
            for element in elements:
                box = self._box(element)
                if not box or min(box[2:]) <= 0:
                    raise ControlError("Studio has a window whose bounds couldn't be verified.")
                out.append(Window(pid, str(self._get(element, "AXTitle") or ""), *box, element))
        return out

    def _check(self, window: Window) -> None:
        if window.identity is None or self.windows().count(window) != 1:
            raise ControlError("Studio's window moved, closed or was replaced.")

    def _focused(self, window: Window) -> bool:
        app = self.ax.AXUIElementCreateApplication(window.pid)
        return self._get(app, "AXFrontmost") and self._get(app, "AXFocusedWindow") == window.identity

    def _front(self, window: Window) -> None:
        """Raise this exact window. Do this before checking its contents, never after deciding where to click."""
        self._check(window)
        if self._focused(window):
            return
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
            if row.get("kCGWindowOwnerPID") != window.pid or row.get("kCGWindowLayer"):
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

    def click(self, window: Window, x: float, y: float) -> None:
        """Send a click only to Studio, without moving the user's pointer or raising a stale window."""
        if not (0 < x < window.w and 0 < y < window.h):
            raise ControlError("The requested button lies outside Studio's window.")
        q, point = self.quartz, (window.x + float(x), window.y + float(y))
        self._window_id(window, point)
        self._guard(window)
        for kind in (q.kCGEventLeftMouseDown, q.kCGEventLeftMouseUp):
            q.CGEventPostToPid(window.pid, q.CGEventCreateMouseEvent(None, kind, point, q.kCGMouseButtonLeft))


def _file_url(path: Path):
    from Foundation import NSURL
    return NSURL.fileURLWithPath_(str(path))
