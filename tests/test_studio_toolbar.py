"""Exercise the native mouse guard with synthetic Studio toolbar captures and a fake clock."""
from dataclasses import replace
import os

from PIL import Image, ImageDraw
import pytest

from bambu_mcp import mac_desk, print_guard, studio_toolbar as toolbar, studio_ui as ui
from test_studio_focus import SessionMouse
from test_x2d7 import MAIN, SEND

DOC = replace(MAIN, identity=object())
LABEL = ui.Word("Print plate", 72, 43, 140, 59, .98)
GREY, HOVER = (107, 107, 107), (48, 221, 112)
# Studio follows the macOS appearance. Its StateColor map repaints these two in dark mode but not the hover shade.
DARK, DARK_GREY = (33, 164, 82), (129, 129, 131)


def image(color=ui.GREEN, scale=1, *, y=38, width=104, arrow=ui.GREEN):
    out = Image.new("RGB", (165 * scale, 75 * scale), "#303232")
    draw = ImageDraw.Draw(out)

    def box(x0, x1, fill):
        draw.rectangle((x0 * scale, y * scale, x1 * scale - 1, (y + 24) * scale - 1), fill=fill)

    box(0, 21, arrow)     # part of Slice plate
    box(31, 55, arrow)    # dropdown stays green even when the button is grey
    box(161 - width, 161, color)
    return out


@pytest.mark.parametrize("scale", [1, 2, 3])
@pytest.mark.parametrize("arrow,color,state", [
    (ui.GREEN, ui.GREEN, "ready"), (ui.GREEN, HOVER, "ready"), (ui.GREEN, GREY, "disabled"),
    (ui.GREEN, (23, 129, 63), "unverified"),
    (DARK, DARK, "ready"), (DARK, HOVER, "ready"), (DARK, DARK_GREY, "disabled"), (DARK, (23, 129, 63), "unverified")])
def test_only_the_enabled_body_counts(scale, arrow, color, state):
    label = ui.Word("Print plate", *(v * scale for v in (72, 43, 140, 59)))
    actual, bounds = toolbar._control(image(color, scale, arrow=arrow), scale, [label])
    assert actual == state
    assert bool(bounds) == (state == "ready")


@pytest.mark.parametrize("words", [[], [LABEL, LABEL], [replace(LABEL, confidence=.65)],
                                   [replace(LABEL, text="Send")], [replace(LABEL, text="Print all")],
                                   [replace(LABEL, text="Print")], [replace(LABEL, text="Export plate")],
                                   [replace(LABEL, x0=34, x1=50)], [replace(LABEL, y0=5, y1=15)]])
def test_label_must_uniquely_match_inside_the_green_body(words):
    assert toolbar._control(image(), 1, words)[1] is None


@pytest.mark.parametrize("options", [{"y": 12}, {"width": 54}, {"width": 134}, {"width": 106}])
def test_other_green_shapes_do_not_count(options):
    assert toolbar._control(image(**options), 1, [LABEL])[1] is None


class Native:
    click = mac_desk.MacDesk.click
    open_print_plate = mac_desk.MacDesk.open_print_plate
    _guard = mac_desk.MacDesk._guard
    _check = mac_desk.MacDesk._check

    def __init__(self):
        self.quartz = SessionMouse()
        self._target = object()
        self.now = 0.
        self.visible = [DOC]
        self.focused = True
        self.color = self.arrow = ui.GREEN
        self.words_seen = [LABEL]
        self.delay = 1
        self.first_down = None
        self.reads = 0

    def _window_id(self, window, point):
        assert window == DOC and point == (1144., 50.)
        return 71

    def _focused(self, window):
        return self.focused

    def _front(self, window):
        assert window is DOC

    def pause(self, seconds):
        self.now += seconds

    def picture(self, window):
        self.reads += 1
        im = Image.new("RGB", (1200, 800))
        im.paste(image(self.color, arrow=self.arrow), (1035, 0))
        return im

    def words(self, crop):
        assert crop.size == (165, 75)
        return self.words_seen

    def windows(self):
        if self.quartz.buttons:
            if self.first_down is None:
                self.first_down = self.now
            if self.now - self.first_down >= self.delay:
                return self.visible + [SEND]
        return self.visible


@pytest.fixture
def native(monkeypatch):
    desk = Native()
    monkeypatch.setattr(ui.time, "monotonic", lambda: desk.now)
    monkeypatch.setattr(ui.time, "sleep", desk.pause)
    return desk


def attempt(native, deadline=100):
    return ui._open(native, DOC.title, {"pid": DOC.pid, "document": DOC.identity}, deadline)


@pytest.mark.parametrize("green,grey", [(ui.GREEN, GREY), (DARK, DARK_GREY)])
def test_wait_for_stable_enabled_body_then_recheck_hover_and_click_once(native, green, grey):
    native.arrow, native.color = green, grey

    def pause(seconds):
        native.now += seconds
        if native.now > 2:
            native.color = green

    native.pause = pause
    native.quartz.after_move = lambda: setattr(native, "color", HOVER)
    assert attempt(native) == (DOC, SEND)
    assert native.reads >= 8 and native.first_down > 2.4
    assert native.quartz.buttons == ["down", "up"]
    assert native.quartz.point == native.quartz.original


@pytest.mark.parametrize("change", ["focus", "label", "disabled", "modal", "moved", "expired"])
def test_changed_control_or_user_intervention_after_hover_blocks_mouse_down(native, change):
    def interrupt():
        if change == "focus":
            native.focused = False
        elif change == "label":
            native.words_seen = [replace(LABEL, text="Send")]
        elif change == "disabled":
            native.color = GREY
        elif change == "modal":
            native.visible.append(replace(SEND, title="Warning"))
        elif change == "moved":
            native.quartz.point = (4., 8.)
        else:
            native.now += 150
    native.quartz.after_move = interrupt
    with pytest.raises(ui.Refused):
        attempt(native)
    assert not native.quartz.buttons


@pytest.mark.parametrize("case", ["disabled", "missing", "unknown"])
def test_no_shortcut_or_click_if_not_ready(native, case):
    if case == "disabled":
        native.color = GREY
    elif case == "missing":
        native.words_seen = []
    else:
        native.words_seen = [replace(LABEL, text="Print all")]
    with pytest.raises(ui.PrintDialogBlocked) as caught:
        attempt(native)
    assert caught.value.reason == ("plate_disabled" if case == "disabled" else "plate_unverified")
    assert caught.value.picture.size == (165, 75)
    assert not native.quartz.events and 20 <= native.now < 21


@pytest.mark.parametrize("fail", [None, "down", "up"])
def test_no_second_input_if_studio_ignores_click_or_post_raises(native, fail):
    native.delay = 22
    native.quartz.fail = fail
    with pytest.raises(ui.PrintDialogBlocked) as caught:
        attempt(native)
    assert caught.value.reason == ("plate_unconfirmed" if fail else "dialog_timeout")
    assert caught.value.picture.size == (165, 75)
    assert native.quartz.buttons.count("down") == 1
    assert native.quartz.buttons.count("up") <= 1


def test_review_hold_is_shared_across_clients_scoped_to_slice_and_expires(tmp_path):
    print_guard.hold_review(tmp_path, "same")
    with pytest.raises(ui.PrintDialogBlocked) as caught:
        print_guard.check_review_hold(tmp_path, "same")
    assert caught.value.reason == "review_hold"
    print_guard.check_review_hold(tmp_path, "other")
    path = print_guard._hold_path(tmp_path, "same")
    os.utime(path, (10, 10))
    print_guard.check_review_hold(tmp_path, "same")
    assert not path.exists()


def test_timeout_reports_changed_focus_without_another_activation_or_click(native):
    native.delay = 100

    def pause(seconds):
        native.now += seconds
        if native.quartz.buttons:
            native.focused = False
            native.color = GREY

    native.pause = pause
    with pytest.raises(ui.PrintDialogBlocked, match="lost focus while waiting") as caught:
        attempt(native)
    assert caught.value.picture.getpixel((70, 44)) == GREY
    assert native.quartz.buttons == ["down", "up"]


def test_late_popup_suppresses_new_screenshot_without_hiding_timeout(native):
    native.visible.append(SEND)
    old = image()
    evidence, detail = toolbar.timeout_evidence(native, DOC, old)
    assert evidence is old and "before the click" in detail and native.reads == 0
    assert not native.quartz.events
