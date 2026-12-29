"""Exercise the native pre-click guard against simulated focus and event changes."""
from dataclasses import replace
from types import SimpleNamespace

import pytest

from bambu_mcp import control, mac_desk, studio_ui as ui
from test_ui_safety import EXPECTED, JOB, Verified
from test_x2d7 import SEND, quick


@pytest.fixture(autouse=True)
def no_hover_delay(monkeypatch):
    monkeypatch.setattr(mac_desk.time, "sleep", lambda _: None)


class SessionMouse:
    """Quartz stand-in with no ability to touch the desktop."""
    kCGEventLeftMouseDown, kCGEventLeftMouseUp, kCGEventMouseMoved = "down", "up", "move"
    kCGMouseButtonLeft = 0
    kCGSessionEventTap = "session"
    kCGEventSourceStateCombinedSessionState = "combined"
    kCGMouseEventClickState = "clicks"

    def __init__(self):
        self.original = self.point = (13.0, 24.0)
        self.held = set()
        self.events = []
        self.after_move = None
        self.fail = None

    @property
    def buttons(self):
        return [e.kind for e in self.events if e.kind in {"down", "up"}]

    def CGEventCreate(self, source):
        return SimpleNamespace(x=self.point[0], y=self.point[1])

    def CGEventGetLocation(self, event):
        return event

    def CGWarpMouseCursorPosition(self, point):
        self.point = point.x, point.y
        return 0

    def CGEventSourceButtonState(self, source, button):
        assert source == self.kCGEventSourceStateCombinedSessionState
        return button in self.held

    def CGEventCreateMouseEvent(self, source, kind, point, button):
        assert button == self.kCGMouseButtonLeft
        return SimpleNamespace(kind=kind, point=tuple(point), flags=None, clicks=None)

    def CGEventSetFlags(self, event, flags):
        event.flags = flags

    def CGEventSetIntegerValueField(self, event, key, value):
        assert key == self.kCGMouseEventClickState
        event.clicks = value

    def CGEventPost(self, tap, event):
        assert tap == self.kCGSessionEventTap
        self.events.append(event)
        if event.kind == self.fail:
            raise OSError("post failed")
        if event.kind == "move":
            self.point = event.point
            if self.after_move:
                self.after_move()


class FocusDesk(Verified):
    click = mac_desk.MacDesk.click
    _guard = mac_desk.MacDesk._guard
    _check = mac_desk.MacDesk._check

    def __init__(self):
        super().__init__()
        self.dialog = replace(SEND, identity=object())
        self._target = self.target
        self.focus = False
        self.window_id = 11
        self.quartz = SessionMouse()

    def keys(self, window, name):
        self.log.append(name)
        if name == "print":
            self.open.append(self.dialog)
        elif name == "escape":
            assert self._focused(window) and window == self.dialog
            self.open.remove(window)

    def _front(self, window):
        assert window == self.dialog and window in self.open
        self.log.append("front")
        self.focus = True

    def _focused(self, window):
        return self.focus and window == self.dialog

    def picture(self, window):
        if window == self.dialog:
            assert self._focused(window)
            self.log.append("inspect")
        return super().picture(window)

    def _window_id(self, window, point):
        assert window == self.dialog
        self.log.append("point")
        return self.window_id

    def live_check(self):
        self.log.append("status")
        self.focus = False


def test_refocus_before_rereading_never_after_deciding_where_to_click(quick):
    desk = FocusDesk()
    ui.send(desk, JOB, {**EXPECTED, "before_send": desk.live_check})
    assert desk.log[:6] == ["print", "front", "inspect", "status", "front", "inspect"]
    assert desk.log[6:] == ["point", "point"]
    mouse = desk.quartz
    assert [e.kind for e in mouse.events] == ["move", "down", "up"]
    assert all(e.flags == 0 for e in mouse.events)
    assert all(e.clicks == 1 for e in mouse.events if e.kind != "move")
    assert all(e.point == (SEND.x + 632.5, SEND.y + 616.5) for e in mouse.events)
    assert mouse.point == mouse.original


def test_refocus_cannot_bypass_a_changed_mapping(quick):
    desk = FocusDesk()

    def front(window):
        FocusDesk._front(desk, window)
        if "status" in desk.log:
            desk.lines[3] = "A1"

    desk._front = front
    with pytest.raises(ui.Refused, match="spool"):
        ui.send(desk, JOB, {**EXPECTED, "before_send": desk.live_check})
    assert not desk.quartz.events and "point" not in desk.log


@pytest.mark.parametrize("change", ["prompt", "replacement", "pid"])
def test_unexpected_window_never_raised_or_dismissed(quick, change):
    desk = FocusDesk()

    def changed():
        desk.live_check()
        if change == "prompt":
            desk.open.append(replace(desk.dialog, title="Warning", identity=object()))
        else:
            desk.open[-1] = replace(desk.dialog, identity=object()) if change == "replacement" else replace(desk.dialog, pid=8)

    with pytest.raises(ui.Refused):
        ui.send(desk, JOB, {**EXPECTED, "before_send": changed})
    assert not desk.quartz.events and desk.log[-1] == "status"


@pytest.mark.parametrize("failure", ["focus", "prepare", "hover", "pointer", "window", "held"])
def test_verified_failure_before_button_post_is_a_refusal(quick, failure):
    desk = FocusDesk()
    mouse = desk.quartz
    if failure == "focus":
        mouse.after_move = lambda: setattr(desk, "focus", False)
    elif failure == "hover":
        mouse.fail = "move"
    elif failure == "pointer":
        mouse.after_move = lambda: setattr(mouse, "point", (52, 69))
    elif failure == "window":
        mouse.after_move = lambda: setattr(desk, "window_id", 22)
    elif failure == "held":
        mouse.after_move = lambda: mouse.held.add(1)
    else:
        create = mouse.CGEventCreateMouseEvent
        mouse.CGEventCreateMouseEvent = lambda src, kind, *args: None if kind == "up" else create(src, kind, *args)
    with pytest.raises(ui.Refused, match="Nothing was sent") as error:
        ui.send(desk, JOB, {**EXPECTED, "before_send": desk.live_check})
    assert isinstance(error.value.__cause__, ui.BeforeInput)
    assert not isinstance(error.value, control.Unconfirmed)
    assert not mouse.buttons and desk.log[-2:] == ["front", "escape"]
    assert [e.kind for e in mouse.events] == ([] if failure == "prepare" else ["move"])
    if failure == "pointer":
        assert mouse.point == (52, 69)
    if failure == "held":
        assert mouse.point == mouse.events[0].point  # no warp while dragging


@pytest.mark.parametrize("expires", [5, 90])
def test_confirmation_or_send_check_expires_during_hover(monkeypatch, expires):
    desk = FocusDesk()
    now = [0.0]
    monkeypatch.setattr(mac_desk.time, "monotonic", lambda: now[0])
    desk.quartz.after_move = lambda: now.__setitem__(0, expires)
    until = 5 if expires == 5 else 600
    with pytest.raises(ui.Refused, match="expired.*Nothing was sent"):
        ui.send(desk, JOB, {**EXPECTED, "until": until, "before_send": desk.live_check})
    assert not desk.quartz.buttons
    assert desk.quartz.point == desk.quartz.original
    assert desk.log[-1] == "escape"


@pytest.mark.parametrize("attempt", ["down", "up"])
def test_post_error_is_uncertain_without_retry_or_cleanup(quick, attempt):
    desk = FocusDesk()
    desk.quartz.fail = attempt
    with pytest.raises(control.Unconfirmed, match="post failed"):
        ui.send(desk, JOB, {**EXPECTED, "before_send": desk.live_check})
    assert desk.quartz.buttons == (["down"] if attempt == "down" else ["down", "up"])
    assert desk.log[-1] == "point"


@pytest.mark.parametrize("button", [0, 1, 2])
def test_held_mouse_button_never_starts_a_drag_or_posts_input(quick, button):
    desk = FocusDesk()
    desk.quartz.held.add(button)
    with pytest.raises(ui.Refused, match="Nothing was sent"):
        ui.send(desk, JOB, {**EXPECTED, "before_send": desk.live_check})
    assert not desk.quartz.events
    assert desk.quartz.point == desk.quartz.original


def test_pointer_restore_failure_does_not_change_a_completed_send(quick):
    desk = FocusDesk()

    def failed_restore(_):
        raise OSError("pointer restoration failed")

    desk.quartz.CGWarpMouseCursorPosition = failed_restore
    ui.send(desk, JOB, {**EXPECTED, "before_send": desk.live_check})
    assert desk.quartz.buttons == ["down", "up"]
    assert "escape" not in desk.log
