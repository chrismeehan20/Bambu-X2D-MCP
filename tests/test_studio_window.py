"""Isolated AX and WindowServer stand-ins. No calls to the user's desktop."""
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from bambu_mcp import mac_desk, slicer, studio_window as sw
from bambu_mcp.control import ControlError


@pytest.fixture
def studio(monkeypatch):
    desk = object.__new__(mac_desk.MacDesk)
    monkeypatch.setattr(mac_desk, "MacDesk", lambda: desk)
    running = SimpleNamespace(processIdentifier=lambda: 7, bundleIdentifier=lambda: slicer.STUDIO_BUNDLE_ID,
                              executableURL=lambda: SimpleNamespace(path=lambda: slicer.BAMBU))
    desk.running_app = SimpleNamespace(runningApplicationsWithBundleIdentifier_=lambda _: [running])
    w = dict(AXRole="AXWindow", AXSubrole="AXStandardWindow", AXMain=True, AXModal=False, AXMinimized=False,
             AXTitle="Review.gcode", AXDocument="file:///Example/Project%20A/Review.gcode.3mf",
             AXSheets=[], AXEdited=False, AXCloseButton="close")
    c = dict(AXRole="AXButton", AXSubrole="AXCloseButton", AXEnabled=True, AXWindow="document")
    app = dict(AXRole="AXApplication", AXWindows=["document"])
    attrs = {"app": app, "document": w, "close": c, "prompt": dict(AXRole="AXWindow", AXSubrole="AXDialog")}
    pressed = []

    def read(item, key, _):
        obj = attrs[item]
        return (0, obj[key]) if key in obj else (-25205, None)

    desk.ax = SimpleNamespace(AXIsProcessTrusted=lambda: True, AXUIElementCreateApplication=lambda _: "app",
                              AXUIElementCopyAttributeValue=read, AXUIElementSetMessagingTimeout=lambda *_: 0,
                              AXUIElementGetPid=lambda item, _: (0, 7),
                              AXUIElementPerformAction=lambda *args: pressed.append(args) or 0)
    rows = [dict(kCGWindowOwnerPID=7, kCGWindowNumber=8, kCGWindowLayer=0, kCGWindowName=w["AXTitle"],
                 kCGWindowBounds=dict(X=10, Y=20, Width=500, Height=300))]
    desk.quartz = SimpleNamespace(kCGWindowListOptionOnScreenOnly=1, kCGWindowListExcludeDesktopElements=2,
                                  kCGNullWindowID=0, CGWindowListCopyWindowInfo=lambda *_: rows)
    desk._box = lambda *_a, **_k: (10, 20, 500, 300)
    return SimpleNamespace(desk=desk, app=app, attrs=attrs, win=w, button=c, pressed=pressed,
                           running=running, row=rows[0], rows=rows)


def test_inspect_and_close_exact_document(studio):
    studio.rows.append({"kCGWindowOwnerPID": 8, "kCGWindowLayer": 8})
    expected = sw.inspect_window(7)
    assert expected == sw.StudioWindow("Review.gcode", False, False, Path("/Example/Project A/Review.gcode.3mf"), 8)
    assert not studio.pressed
    sw.close_window(7, expected)
    assert studio.pressed == [("close", "AXPress")]


@pytest.mark.parametrize("key,value", [
    ("AXTitle", " *Review"), ("AXTitle", "* Review"), ("AXEdited", True), ("AXDocumentEdited", True),
    ("AXMain", False), ("AXMinimized", True), ("AXModal", True), ("AXSheets", ["save"]),
])
def test_changed_or_blocked_document(studio, key, value):
    before = sw.inspect_window(7)
    studio.win[key] = value
    studio.row["kCGWindowName"] = studio.win["AXTitle"]
    current = sw.inspect_window(7)
    assert current.modified if key in ("AXTitle", "AXEdited", "AXDocumentEdited") else current.blocked
    for expected in (before, current):
        with pytest.raises(ControlError):
            sw.close_window(7, expected)
    assert not studio.pressed


@pytest.mark.parametrize("case", ["hidden", "duplicate", "CG prompt", "AX prompt", "bounds", "title", "no ID"])
def test_missing_or_ambiguous_windows_are_blocked(studio, case):
    if case == "hidden":
        studio.row["kCGWindowAlpha"] = 0
    if case == "duplicate":
        studio.rows.append(dict(studio.row))
    if case == "CG prompt":
        studio.rows.append(dict(kCGWindowOwnerPID=7, kCGWindowLayer=8))
    if case == "AX prompt":
        studio.app["AXWindows"].append("prompt")
    if case == "bounds":
        studio.row["kCGWindowBounds"]["Width"] += 30
    if case == "title":
        studio.row["kCGWindowName"] = "Other"
    if case == "no ID":
        del studio.row["kCGWindowNumber"]
    current = sw.inspect_window(7)
    assert current.blocked
    with pytest.raises(ControlError):
        sw.close_window(7, current)
    assert not studio.pressed


@pytest.mark.parametrize("case", ["wrong pid", "bad app", "denied", "extra", "missing", "dialog", "blank",
                                  "nonlocal", "stale", "slow", "fault"])
def test_uncertain_identity_raises(studio, case):
    if case == "wrong pid":
        studio.desk.ax.AXUIElementGetPid = lambda *_: (0, 8)
    if case == "bad app":
        studio.running.executableURL = lambda: SimpleNamespace(path=lambda: "/tmp/Other")
    if case == "denied":
        studio.desk.ax.AXIsProcessTrusted = lambda: False
    if case == "extra":
        studio.app["AXWindows"].append("document")
    if case == "missing":
        studio.app["AXWindows"].clear()
    if case == "dialog":
        studio.win["AXSubrole"] = "AXDialog"
    if case == "blank":
        studio.win["AXTitle"] = ""
    if case == "nonlocal":
        studio.win["AXDocument"] = "file://otherserver/Other.3mf"
    if case in ("stale", "slow"):
        read = studio.desk.ax.AXUIElementCopyAttributeValue
        key = "AXEdited" if case == "stale" else "AXTitle"
        studio.desk.ax.AXUIElementCopyAttributeValue = lambda el, k, o: (-25204, None) if k == key else read(el, k, o)
    if case == "fault":
        studio.desk.quartz.CGWindowListCopyWindowInfo = lambda *_: [None]
    with pytest.raises(ControlError):
        sw.inspect_window(7)
    assert not studio.pressed


@pytest.mark.parametrize("key,value", [
    ("AXRole", "AXGroup"), ("AXEnabled", False), ("AXWindow", "prompt"), ("AXSubrole", "AXCancelButton"),
    ("AXHidden", True),
])
def test_other_controls_are_never_pressed(studio, key, value):
    studio.button[key] = value
    with pytest.raises(ControlError):
        sw.close_window(7, sw.inspect_window(7))
    assert not studio.pressed


def test_absent_document_path_and_replaced_window(studio):
    del studio.win["AXDocument"]
    current = sw.inspect_window(7)
    assert current.document is None
    for old in (replace(current, window_id=4), replace(current, title="Other"),
                replace(current, document=Path("/Example/Review.gcode.3mf"))):
        with pytest.raises(ControlError):
            sw.close_window(7, old)
    assert not studio.pressed


def test_sheet_exposed_only_through_children(studio):
    del studio.win["AXSheets"]
    assert sw.inspect_window(7).blocked
    studio.win["AXChildren"] = ["close"]
    assert not sw.inspect_window(7).blocked
    studio.attrs["save"] = {"AXRole": "AXSheet"}
    studio.win["AXChildren"].append("save")
    assert sw.inspect_window(7).blocked
    assert not studio.pressed


def test_change_during_button_lookup(studio):
    read = studio.desk.ax.AXUIElementCopyAttributeValue

    def race(item, key, out):
        if key == "AXEnabled":
            studio.win["AXEdited"] = True
        return read(item, key, out)

    studio.desk.ax.AXUIElementCopyAttributeValue = race
    with pytest.raises(ControlError):
        sw.close_window(7, sw.inspect_window(7))
    assert not studio.pressed


def test_uncertain_close_never_retries(studio):
    studio.desk.ax.AXUIElementPerformAction = lambda *args: studio.pressed.append(args) or -25204
    with pytest.raises(ControlError):
        sw.close_window(7, sw.inspect_window(7))
    assert studio.pressed == [("close", "AXPress")]
