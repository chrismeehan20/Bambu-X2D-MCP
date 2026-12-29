"""No Studio, Accessibility, screen capture or printer calls. Images and event targets are stand-ins."""
import subprocess
from dataclasses import replace
from types import SimpleNamespace

import pytest

from bambu_mcp import control, mac_desk, studio_ui as ui
from test_x2d7 import Desk, MAIN, SEND, WANT, quick

SERIAL = "20P0123456ABC"
NAME = "Workshop X2D"
JOB = MAIN.title
EXPECTED = {**WANT, "job": JOB, "plate": 1, "bed": "textured_plate", "filaments": [1], "pid": MAIN.pid}
LINES = [JOB, NAME, "5.31g", "A4", "Send"]


class Verified(Desk):
    target = ui.Target(SERIAL, NAME)

    def __init__(self, lines=LINES, **kwargs):
        super().__init__(list(lines), **kwargs)

    def words(self, picture):
        return [ui.Word("Send", 616, 609, 648, 623) if w.text == "Send" else w for w in super().words(picture)]


def actions(desk):
    return [x for x in desk.log if isinstance(x, tuple)]


@pytest.mark.parametrize("bad", [
    ["Other X2D"], ["Bambu Lab X2D"], [NAME, "Printer: Somebody else's printer"], [NAME, "20PAAA1111"],
    [NAME, NAME], [NAME, "Plate 2"], [NAME, "Engineering Plate"], [NAME, "offline"], [NAME, "Warning"],
    [NAME, "External spool"], [NAME, "A4"], [NAME, "5.31g"], [NAME, "Send"],
])
def test_ambiguous_wrong_or_extra_evidence_prevents_send(quick, bad):
    desk = Verified([JOB, *bad, "5.31g", "A4", "Send"])
    with pytest.raises(ui.Refused):
        ui.send(desk, JOB, EXPECTED)
    assert not actions(desk)


@pytest.mark.parametrize("lines", [
    [JOB, NAME, "531g", "A4", "Send"],
    [JOB, NAME, "5.31g", "A4", "Continue"],
    [JOB, NAME, "5.31g", "A4", "Send now"],
    [JOB + "-different", NAME, "5.31g", "A4", "Send"],
    ["Copied-" + JOB, NAME, "5.31g", "A4", "Send"],
    ["KMTRWE-5.31g-A4", NAME, "Send"],
])
def test_ocr_must_identify_exact_job_weight_and_button(quick, lines):
    desk = Verified(lines)
    with pytest.raises(ui.Refused):
        ui.send(desk, JOB, EXPECTED)
    assert not actions(desk)


def test_a_send_label_outside_the_green_button_is_not_enough(quick):
    desk = Verified()
    desk.words = Desk.words.__get__(desk)
    with pytest.raises(ui.Refused, match="labelled Send"):
        ui.send(desk, JOB, EXPECTED)
    assert not actions(desk)


@pytest.mark.parametrize("slots,shown", [
    (["A4", "A2"], ["1: A2", "2: A4"]), (["A4", "A2"], ["2: A4", "1: A2"]),
    (["A4", "A2"], ["A4", "A2"]), (["A4", "A4"], ["1: A4"]),
    (["external spool (main nozzle)"], ["Ext"]), (["external spool (main nozzle)"], ["Ext Auxiliary"]),
])
def test_spool_ids_and_external_nozzles_cannot_be_guessed(quick, slots, shown):
    desk = Verified([JOB, SERIAL, "5.31g", *shown, "Send"])
    with pytest.raises(ui.Refused):
        ui.send(desk, JOB, {**EXPECTED, "slots": slots, "filaments": list(range(1, len(slots) + 1))})
    assert not actions(desk)


def test_verified_send_uses_the_original_slice_without_reslicing(quick):
    desk = Verified([JOB, "Printer: " + SERIAL, "5,31 g", "Filament 1: HT-A", "3: Ext Main", "Send"])
    ui.send(desk, JOB, {**EXPECTED, "filaments": [1, 3], "slots": ["HT-A", "external spool (main nozzle)"]})
    assert desk.log == ["print", ("click", SEND.title, 632, 616)]


@pytest.mark.parametrize("other", [SEND, MAIN, replace(MAIN, pid=9), replace(SEND, title="")])
def test_no_shortcuts_to_ambiguous_or_preexisting_dialogs(quick, other):
    desk = Verified(extra=[other])
    with pytest.raises(ui.Refused):
        ui.rehearse(desk, JOB, EXPECTED)
    assert not desk.log


@pytest.mark.parametrize("main", [replace(MAIN, title="*" + JOB), replace(MAIN, title=JOB + "-Old"), replace(MAIN, pid=9)])
def test_edited_replaced_or_similar_file_never_receives_a_shortcut(quick, main):
    desk = Verified()
    desk.open = [main]
    with pytest.raises(ui.Refused):
        ui.send(desk, JOB, EXPECTED)
    assert not desk.log


def test_final_check_catches_a_changed_spool_after_printer_check(quick):
    desk = Verified()
    with pytest.raises(ui.Refused, match="spool"):
        ui.send(desk, JOB, {**EXPECTED, "before_send": lambda: desk.lines.__setitem__(3, "B4")})
    assert desk.log == ["print", "escape"]


def test_a_late_prompt_does_not_even_receive_escape(quick):
    desk = Verified()
    with pytest.raises(ui.Refused, match="Warning"):
        ui.send(desk, JOB, {**EXPECTED, "before_send": lambda: desk.open.append(replace(SEND, title="Warning"))})
    assert desk.log == ["print"]


def test_confirmation_must_still_be_valid_at_the_final_check(monkeypatch):
    clock = [0]
    monkeypatch.setattr(ui.time, "monotonic", lambda: clock[0])
    desk = Verified()
    with pytest.raises(ui.Refused, match="expired"):
        ui.send(desk, JOB, {**EXPECTED, "until": 600, "before_send": lambda: clock.__setitem__(0, 601)})
    assert not actions(desk)


def test_send_that_might_have_happened_is_never_reported_as_a_refusal_before_sending(quick):
    desk = Verified(after_click=[replace(SEND, title="Warning")])
    with pytest.raises(control.Unconfirmed):
        ui.send(desk, JOB, EXPECTED)
    assert len(actions(desk)) == 1


@pytest.mark.parametrize("lines,state", [
    (["Other X2D", JOB], "RUNNING"), ([NAME, JOB + "-Other"], "RUNNING"), ([NAME, JOB], "PAUSE"),
    ([NAME, JOB, "Offline"], "RUNNING"), ([NAME], "RUNNING"), ([NAME, JOB], "UNKNOWN"),
])
def test_device_needs_the_paired_printer_and_active_job(lines, state):
    desk = Verified(lines)
    desk.buttons["Pause"] = "pause"
    ui.for_job(desk, {"job": JOB, "state": state})
    with pytest.raises(control.ControlError):
        ui.press_job_button(desk, "pause")
    assert not desk.log


def test_pause_uses_the_exact_printer_and_job():
    desk = Verified([NAME, JOB])
    desk.buttons["Pause"] = "pause"
    ui.for_job(desk, {"job": JOB, "state": "RUNNING"})
    ui.press_job_button(desk, "pause")
    assert desk.log == [("press", "pause")]


def test_only_the_stop_question_may_be_answered(quick):
    desk = Desk(["Delete all files?", "Yes", "No"], after_click=[replace(SEND, title=ui.STOP_TITLE)])
    desk.buttons["Stop"] = "stop"
    with pytest.raises(control.Unconfirmed):
        ui.press_job_button(desk, "stop")
    assert desk.log == [("press", "stop")]


def test_lost_stop_confirmation_is_uncertain_and_cannot_trigger_a_retry(quick):
    desk = Desk()
    desk.buttons["Stop"] = "stop"
    with pytest.raises(control.Unconfirmed):
        ui.press_job_button(desk, "stop")
    assert desk.log == [("press", "stop")]


def native_stub():
    desk = object.__new__(mac_desk.MacDesk)
    desk._target = ui.Target(SERIAL, NAME)
    desk._front = lambda *_: None
    return desk


def test_native_button_search_refuses_duplicate_enabled_controls():
    desk = native_stub()
    tree = {"AXChildren": [{"AXRole": "AXButton", "AXTitle": "Stop", "AXEnabled": True} for _ in range(2)]}
    desk._box = lambda *_: (20, 20, 40, 30)
    desk._get = lambda element, key: element.get(key)
    with pytest.raises(control.ControlError, match="multiple"):
        desk.button(replace(MAIN, identity=tree), "Stop")


def test_native_capture_timeout_is_a_control_error(monkeypatch):
    desk = native_stub()
    desk._window_id = lambda *_: 44

    def timed_out(*args, **kwargs):
        raise subprocess.TimeoutExpired("fake", 10)

    monkeypatch.setattr(mac_desk.subprocess, "run", timed_out)
    with pytest.raises(control.ControlError, match="timed out"):
        desk.picture(SEND)


def test_native_click_needs_unobstructed_bound_window_and_focus():
    desk = native_stub()
    window = replace(SEND, identity=object())
    desk.windows = lambda: [window]
    desk._focused = lambda _: False
    bounds = dict(X=SEND.x, Y=SEND.y, Width=SEND.w, Height=SEND.h)
    rows = [dict(kCGWindowOwnerPID=7, kCGWindowBounds=bounds, kCGWindowNumber=3)]
    desk.quartz = SimpleNamespace(kCGWindowListOptionOnScreenOnly=1, kCGWindowListExcludeDesktopElements=2,
                                  kCGNullWindowID=0, CGWindowListCopyWindowInfo=lambda *_: rows)
    with pytest.raises(control.ControlError, match="lost focus"):
        desk.click(window, 632, 616)
    desk._focused = lambda _: True
    rows[0]["kCGWindowLayer"] = 8
    desk._get = lambda _, key: "AXStandardWindow"
    with pytest.raises(control.ControlError, match="obscured"):
        desk._window_id(window)
    desk._get = lambda _, key: "AXDialog"
    assert desk._window_id(window) == 3
    rows[0]["kCGWindowLayer"] = 9
    with pytest.raises(control.ControlError, match="obscured"):
        desk._window_id(window)
    rows[0]["kCGWindowLayer"] = 8
    rows.insert(0, dict(kCGWindowOwnerPID=111, kCGWindowBounds=bounds, kCGWindowNumber=17))
    with pytest.raises(control.ControlError, match="obscured"):
        desk.click(window, 632, 616)
    desk.windows = lambda: [replace(window, identity=object())]
    with pytest.raises(control.ControlError, match="replaced"):
        desk.click(window, 632, 616)


@pytest.mark.parametrize("text", [JOB, NAME, "A4", "5.31g", "Send"])
def test_low_confidence_ocr_is_not_confirmation(quick, text):
    desk = Verified()
    words = desk.words
    desk.words = lambda im: [replace(w, confidence=0.1) if w.text == text else w for w in words(im)]
    with pytest.raises(ui.Refused, match="confidently"):
        ui.send(desk, JOB, EXPECTED)
    assert not actions(desk)


@pytest.mark.parametrize("first", [True, False])
def test_permissions_and_active_job_checked_again_before_each_stop_action(quick, first):
    desk = Verified([NAME, JOB], after_click=[replace(SEND, title=ui.STOP_TITLE)])
    desk.buttons["Stop"] = "stop"

    def authorized():
        if first or desk.log:
            raise control.ControlError("Print changed")

    ui.for_job(desk, {"job": JOB, "state": "RUNNING"}, before_press=authorized)
    with pytest.raises(control.ControlError if first else control.Unconfirmed, match="Print changed"):
        ui.press_job_button(desk, "stop")
    assert desk.log == ([] if first else [("press", "stop")])


@pytest.mark.parametrize("bundle, pid, executable", [
    ("other", 7, mac_desk.slicer.BAMBU), (mac_desk.slicer.STUDIO_BUNDLE_ID, 0, mac_desk.slicer.BAMBU),
    (mac_desk.slicer.STUDIO_BUNDLE_ID, 7, "/fake/BambuStudio"),
])
def test_native_verifies_bundle_path_and_pid_before_any_ax_access(bundle, pid, executable):
    desk = native_stub()
    app = SimpleNamespace(bundleIdentifier=lambda: bundle, processIdentifier=lambda: pid,
                          executableURL=lambda: SimpleNamespace(path=lambda: executable))
    desk.running_app = SimpleNamespace(runningApplicationsWithBundleIdentifier_=lambda _: [app])
    with pytest.raises(control.ControlError, match="identity"):
        desk.windows()


def test_permission_check_never_prompts_during_health_check():
    desk, prompts = native_stub(), []
    desk.ax = SimpleNamespace(AXIsProcessTrusted=lambda: False)
    desk.quartz = SimpleNamespace(CGPreflightScreenCaptureAccess=lambda: False,
                                  CGRequestScreenCaptureAccess=lambda: prompts.append(True))
    assert len(desk.missing()) == 2
    assert prompts == []
    assert len(desk.missing(request=True)) == 2
    assert prompts == [True]


@pytest.mark.parametrize("holder, says, never", [
    ("/Applications/Claude.app/Contents/MacOS/Claude", "Turn on Claude under", "own Python"),
    ("/Users/me/uv/python/bin/python3.13", "click + and add /Users/me/uv/python/bin/python3.13", "Turn on this app"),
])
def test_missing_permission_names_the_program_that_macos_checks(monkeypatch, holder, says, never):
    monkeypatch.setattr(mac_desk, "permission_holder", lambda: holder)
    desk = native_stub()
    desk.ax = SimpleNamespace(AXIsProcessTrusted=lambda: True)
    desk.quartz = SimpleNamespace(CGPreflightScreenCaptureAccess=lambda: False)
    [advice] = desk.missing()
    assert says in advice and "Screen & System Audio Recording" in advice
    assert never not in advice


def test_permission_holder_falls_back_to_this_python(monkeypatch):
    monkeypatch.setattr(mac_desk.ctypes, "CDLL", lambda _: SimpleNamespace())
    assert mac_desk.permission_holder() == mac_desk.os.path.realpath(mac_desk.sys.executable)


def test_confirmation_bound_to_the_original_window_even_in_the_same_process(quick):
    desk = Verified()
    main = replace(MAIN, identity=object())
    desk.open = [main]
    ui.rehearse(desk, JOB, EXPECTED)
    desk.open = [replace(main, identity=object())]
    desk.log.clear()
    with pytest.raises(ui.Refused, match="replaced"):
        ui.send(desk, JOB, {**EXPECTED, "document": desk.reviewed_document})
    assert not desk.log
