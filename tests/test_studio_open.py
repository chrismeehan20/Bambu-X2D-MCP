"""Check Studio's Open command without sending events to Studio or System Events."""
import subprocess
import sys
from types import SimpleNamespace

import pytest

from bambu_mcp import mac_desk, slicer, studio_focus
from bambu_mcp.control import ControlError


def test_health_and_loader_resolve_the_same_command():
    for script in (slicer._GUI_CHECK_SCRIPT, slicer._LOAD_SCRIPT):
        assert script.startswith(slicer._OPEN_MENU)
        assert script.count("my openItem(p)") == 1
    assert "click " not in slicer._GUI_CHECK_SCRIPT
    loader = slicer._LOAD_SCRIPT
    assert loader.index("enabled of itemToOpen") < loader.index("click itemToOpen")
    assert loader.count("my sameDocument(p, thePid, oldTitle)") >= 5
    menu = loader[loader.index("set itemToOpen"):loader.index("click itemToOpen")]
    assert "my sameDocument(p, thePid, oldTitle)" in menu
    assert 'if documentTitle is not missing value then return ""' in loader


def test_open_panel_stays_indexed_to_its_process_through_sheet_changes():
    loader = slicer._LOAD_SCRIPT
    # Returning an object from System Events can replace its PID and index
    # with a non-unique app/window name even before the first sheet query.
    assert 'windows of p whose name is "Open"' not in loader
    assert 'window "Open"' not in loader and "contents of w" not in loader
    assert "my isDialogRole(subrole of w)" in loader
    assert 'role of sheet 1 of w' in loader
    assert 'set chooser to a reference to window idx of p' in loader
    assert 'set chooser to a reference to sheet 1 of window idx of p' in loader
    assert 'if (my openChooser(p)) is not my openedPanel' in loader
    assert 'set entry to value of attribute "AXFocusedUIElement"' not in loader
    assert 'set entry to a reference to text field 1 of sheet 1 of chooser' in loader
    assert '"PathTextField"' in loader and '"GoToWindow"' in loader
    assert 'splitter group 1 of chooser' in loader and '"OKButton"' in loader
    assert 'is not expectedFolder' in loader and '{-1719, -1728}' in loader
    for event in ('keystroke "g"', 'key code 36', 'click button "Open"', 'click button "Cancel"'):
        assert loader.count(event) == 1
    assert 'key code 53' not in loader  # no blind dismissal of a replacement sheet


def test_loading_a_review_requires_a_clean_exact_title_and_one_attempt(tmp_path, monkeypatch):
    calls = []
    path = tmp_path / "New review.gcode.3mf"
    title = "Earlier review.gcode - BambuStudio"

    def timeout(cmd, **kwargs):
        calls.append(cmd)
        assert kwargs["input"] == slicer._LOAD_SCRIPT
        raise subprocess.TimeoutExpired(cmd, kwargs["timeout"])

    monkeypatch.setattr(slicer.subprocess, "run", timeout)
    for pid, old in ((0, title), (True, title), (5, ""), (5, "* " + title), (5, "*" + title), (5, "  * " + title)):
        assert slicer._load_in_running_studio(pid, path, old).startswith("blocked:")
    assert calls == []
    assert "timed out" in slicer._load_in_running_studio(5, path, title)
    assert calls == [["osascript", "-", "5", str(path), path.stem, title, path.parent.name]]


@pytest.mark.parametrize("front,can_wake,allowed", [(8, False, False), (None, True, False),
                                                   (8, True, True), (5, False, True)])
def test_review_never_takes_focus_from_an_intervening_app(monkeypatch, tmp_path, front, can_wake, allowed):
    calls = []

    def run(cmd, **kwargs):
        calls.append(cmd)
        return SimpleNamespace(returncode=0, stdout="loaded:Job", stderr="")

    monkeypatch.setattr(slicer.subprocess, "run", run)
    monkeypatch.setattr(studio_focus, "_front_pid", lambda: front)
    token = studio_focus._interaction.set(studio_focus._Focus(5, lambda: can_wake))
    try:
        result = slicer._load_in_running_studio(5, tmp_path / "Job.3mf", "Previous")
    finally:
        studio_focus._interaction.reset(token)
    if allowed:
        assert result == "loaded:Job" and len(calls) == 1 and calls[0][-1] == str(front)
    else:
        assert result.startswith("blocked:Focus changed") and not calls


@pytest.mark.parametrize("code", [-1719, -1728])
def test_unresolved_window_change_never_repeats_the_load(monkeypatch, tmp_path, code):
    calls = []

    def run(cmd, **kwargs):
        calls.append(cmd)
        return SimpleNamespace(returncode=1, stdout="", stderr=f"System Events: Invalid index. ({code})")

    monkeypatch.setattr(slicer.subprocess, "run", run)
    result = slicer._load_in_running_studio(5, tmp_path / "Job.3mf", "Previous")
    assert result.startswith("error:") and "Do not repeat" in result and len(calls) == 1


@pytest.mark.skipif(sys.platform != "darwin", reason="AppleScript requires macOS")
def test_focus_and_stale_reference_handling_with_simulated_window_reads():
    loader = slicer._LOAD_SCRIPT
    pure = loader[loader.index("on settleFocus("):loader.index("end mainTitle") + len("end mainTitle")]
    assert not any(s in pure for s in ("tell application", "click ", "keystroke ", "key code "))
    # Stubs throw exactly the transient System Events errors seen while the
    # window count was changing. Only the pure handlers above run on this Mac.
    checks = r'''
property observations : {10, 10, 11, 11, 11}
property reads : 0
on activePid()
  set v to first item of observations
  set observations to rest of observations
  return v
end activePid
on scanChooser(p)
  set reads to reads + 1
  if reads is 1 then error "window gone" number -1719
  if reads is 2 then error "sheet gone" number -1728
  return {"open_panel", 1, 0}
end scanChooser
on scanTitle(p)
  set reads to reads + 1
  error "failure" number p
end scanTitle
if not my settleFocus(10, 11) or observations is not {} then error "did not await stable activation"
set observations to {10, 11, 10}
if my settleFocus(10, 11) then error "ignored return to original app"
set observations to {10, 12}
if my settleFocus(10, 11) then error "ignored third app"
if (my focusLost("before path", false)) does not start with "blocked:" then error "pre-input"
if (my focusLost("after path", true)) does not start with "error:" then error "uncertain handoff"
if (my openChooser(11)) is not {"open_panel", 1, 0} or reads is not 3 then error "transient read"
repeat with codeValue in {-1719, -1728, -1743}
  set reads to 0
  set c to contents of codeValue
  try
    my mainTitle(c)
    error "missing error"
  on error errm number errnum
    if errnum is not c then error errm number errnum
  end try
  if c is -1743 and reads is not 1 then error "retried denial"
  if c is not -1743 and reads is not 4 then error "incorrect retry count"
end repeat
'''
    subprocess.run(["/usr/bin/osascript", "-"], input=pure + checks, text=True, check=True, timeout=10)


@pytest.mark.skipif(sys.platform != "darwin", reason="AppleScript requires macOS")
def test_preview_title_match_rejects_other_revisions_and_longer_names():
    script = slicer._LOAD_SCRIPT
    pure = script[script.index("on plainTitle(t)"):script.index("end isLoaded") + len("end isLoaded")]
    assert "tell application" not in pure
    checks = r'''
repeat with titleText in {"ABC-Job.gcode", "ABC-Job.gcode.3mf", "ABC-Job.gcode - BambuStudio", "ABC-Job.gcode.3mf - Bambu Studio 2.9"}
  if not my isLoaded(contents of titleText, "ABC-Job.gcode") then error "missing title"
end repeat
repeat with titleText in {"abc-Job.gcode", "ABC-Job.gcode.3mf.bak", "ABC-Job.gcode - another", "ABD-Job.gcode"}
  if my isLoaded(contents of titleText, "ABC-Job.gcode") then error "wrong title"
end repeat
'''
    subprocess.run(["/usr/bin/osascript", "-"], input=pure + checks, text=True, check=True, timeout=10)


@pytest.mark.skipif(sys.platform != "darwin", reason="AppleScript requires macOS")
def test_open_rules_only_recognize_unique_commands_and_dialog_roles():
    # Only the pure handlers run. Separators can have no accessible name.
    assert "tell application" not in slicer._OPEN_RULES
    checks = r'''
repeat with titleText in {"Open Project...", "Open Project…", "Open Project"}
  set expected to contents of titleText
  if my openProjectName({"New Project", missing value, expected, "Recent projects"}) is not expected then error expected
end repeat
repeat with names in {{}, {"Open Project copy", "Open Recent Project", "Open"}, {"Open Project…", "Open Project..."}, {"Open Project", "Open Project"}}
  if my openProjectName(contents of names) is not missing value then error "ambiguous menu"
end repeat
if not (my isDialogRole("AXDialog") and my isDialogRole("AXSystemDialog")) then error "missing role"
if my isDialogRole("AXStandardWindow") or my isDialogRole(missing value) then error "ordinary window"
'''
    subprocess.run(["/usr/bin/osascript", "-"], input=slicer._OPEN_RULES + checks, text=True, check=True, timeout=10)


@pytest.mark.skipif(sys.platform != "darwin", reason="AppleScript requires macOS")
@pytest.mark.parametrize("script", ["_GUI_CHECK_SCRIPT", "_LOAD_SCRIPT"])
def test_open_scripts_compile_without_executing(script, tmp_path):
    subprocess.run(["/usr/bin/osacompile", "-o", str(tmp_path / "test.scpt"), "-"],
                   input=getattr(slicer, script), text=True, check=True, timeout=15)


def fake_studio(monkeypatch):
    """An idle Studio with a single window and no input or activation APIs."""
    commands = [dict(AXRole="AXMenuItem", AXTitle="Open Project...", AXEnabled=True)]
    menu = dict(AXRole="AXMenu", AXChildren=commands)
    file = dict(AXRole="AXMenuBarItem", AXTitle="File", AXChildren=[menu])
    app = dict(AXRole="AXApplication", AXWindows=[dict(AXTitle="Job")], AXMenuBar=dict(AXChildren=[file]))
    running = SimpleNamespace(processIdentifier=lambda: 7, bundleIdentifier=lambda: slicer.STUDIO_BUNDLE_ID,
                              executableURL=lambda: SimpleNamespace(path=lambda: slicer.BAMBU))
    desk = object.__new__(mac_desk.MacDesk)
    desk.running_app = SimpleNamespace(runningApplicationsWithBundleIdentifier_=lambda _: [running])
    desk._box = lambda _, **kw: (0, 0, 100, 100)
    calls = []

    def timeout(element, seconds):
        assert isinstance(element, dict)
        calls.append(seconds)
        return 0

    def read(element, key, _):
        calls.append(key)
        return (0, element[key]) if key in element else (-25205, None)

    desk.ax = SimpleNamespace(AXIsProcessTrusted=lambda: True, AXUIElementCreateApplication=lambda pid: app,
                              AXUIElementSetMessagingTimeout=timeout, AXUIElementCopyAttributeValue=read)
    monkeypatch.setattr(mac_desk, "MacDesk", lambda: desk)
    result = SimpleNamespace(returncode=0, stdout="ok:no:0", stderr="")
    monkeypatch.setattr(slicer.subprocess, "run", lambda *args, **kwargs: result)
    return desk, commands, calls, result


def test_window_reads_share_one_budget_and_restore_element_timeouts(monkeypatch):
    desk, _, calls, _ = fake_studio(monkeypatch)
    assert [w.title for w in desk.windows()] == ["Job"]
    assert calls == [2.0, "AXRole", 0.0, 2.0, "AXWindows", 0.0, 2.0, "AXSheets", 0.0, 2.0, "AXTitle", 0.0]
    del desk.ax.AXUIElementSetMessagingTimeout
    assert [w.title for w in desk.windows()] == ["Job"]


def test_empty_system_events_result_probes_only_verified_studio(monkeypatch):
    desk, commands, calls, _ = fake_studio(monkeypatch)
    assert not slicer.gui_check(8)["open_project_item"] and not calls
    desk.ax.AXIsProcessTrusted = lambda: False
    assert not slicer.gui_check(7)["open_project_item"] and not calls
    desk.ax.AXIsProcessTrusted = lambda: True
    assert slicer.gui_check(7) == dict(automation_allowed=True, windows=1, open_project_item=True, via_accessibility=True)
    commands[0]["AXEnabled"] = False
    assert not slicer.gui_check(7)["open_project_item"]
    commands[0].update(AXEnabled=True, AXTitle="Open Project copy")
    assert not slicer.gui_check(7)["open_project_item"]
    commands[0]["AXTitle"] = "Open Project…"
    assert slicer.gui_check(7)["open_project_item"]
    commands.append(dict(commands[0]))
    assert not slicer.gui_check(7)["open_project_item"]


def test_ax_fallback_cannot_override_a_denial_or_a_populated_result(monkeypatch):
    _, _, calls, result = fake_studio(monkeypatch)
    result.stdout = "ok:no:1"
    assert not slicer.gui_check(7)["open_project_item"]
    result.returncode, result.stderr = 1, "-1743"
    assert slicer.gui_check(7)["automation_allowed"] is False
    assert not calls


def test_cold_studio_timeout_never_counts_as_a_window_or_command(monkeypatch):
    desk, _, calls, _ = fake_studio(monkeypatch)
    desk.ax.AXUIElementCopyAttributeValue = lambda *_: (-25204, None)
    with pytest.raises(ControlError, match="in time"):
        desk.windows()
    assert calls == [2.0, 0.0, 2.0, 0.0]
    assert slicer.gui_check(7) == dict(automation_allowed=True, windows=0, open_project_item=False)


def test_system_events_preserves_process_identity_even_with_multiple_studios():
    for script in (slicer._LOAD_SCRIPT, slicer._GUI_CHECK_SCRIPT):
        # Assigning a process object by name can silently resolve to another Studio PID.
        assert "set p to first process" not in script
        assert "set p to a reference to application process id processId" in script
        assert "if (unix id of p) is not thePid then error" in script


def test_exact_document_scopes_ax_reads_without_hiding_related_sheets():
    class BridgedInt(int):
        pass
    desk = object.__new__(mac_desk.MacDesk)
    rows = [{"kCGWindowOwnerPID": BridgedInt(7), "kCGWindowName": "ABCDEF-Caps.gcode"},
            {"kCGWindowOwnerPID": 8, "kCGWindowName": "* ABCDEF-Caps.gcode"},
            {"kCGWindowOwnerPID": 9, "kCGWindowName": "ABCDEF-Caps.gcode"}]
    desk.quartz = SimpleNamespace(kCGWindowListOptionOnScreenOnly=1, kCGWindowListExcludeDesktopElements=2,
                                  kCGNullWindowID=0, CGWindowListCopyWindowInfo=lambda *_: rows)
    desk._studio_pids = lambda: [7, 8]
    desk.bind_document("ABCDEF-Caps")
    assert desk._document_pids([7, 8]) == [7]
    assert type(desk._document_pids([7, 8])[0]) is int
    desk._app_windows = lambda pid, **kw: (None, [dict(AXTitle="ABCDEF-Caps.gcode", AXSheets=[dict(AXTitle="Modal")])])
    desk._get = lambda element, key, **kw: element.get(key)
    desk._box = lambda _, **kw: (0, 0, 100, 100)
    assert [w.title for w in desk.windows()] == ["ABCDEF-Caps.gcode", "Modal"]
    rows[1]["kCGWindowName"] = "ABCDEF-Caps"
    with pytest.raises(ControlError, match="More than one"):
        desk.windows()
    rows.clear()
    assert desk.windows() == []


def test_job_window_hint_requires_a_unique_visible_match():
    from bambu_mcp import studio_ui
    desk = object.__new__(mac_desk.MacDesk)
    desk._target = studio_ui.Target("20PTESTX", "Test printer")
    rows = [{"kCGWindowOwnerPID": 8, "kCGWindowName": "* Old project"},
            {"kCGWindowOwnerPID": 10, "kCGWindowName": "CREDIT-Test.gcode"}]
    desk.quartz = SimpleNamespace(kCGWindowListOptionOnScreenOnly=1, kCGWindowListExcludeDesktopElements=2,
                                  kCGNullWindowID=0, CGWindowListCopyWindowInfo=lambda *_: rows)
    desk._studio_pids = lambda: [8, 10]
    studio_ui.for_job(desk, {"job": "CREDIT-Test", "state": "FINISH"})
    assert desk._document_pids([8, 10]) == [8, 10]
    studio_ui.for_job(desk, {"job": "Other", "state": "RUNNING"})
    assert desk._document_pids([8, 10]) == [8, 10]
    studio_ui.for_job(desk, {"job": "CREDIT-Test.gcode.3mf", "state": "RUNNING"})
    assert desk._document_pids([8, 10]) == [10]
    rows[0]["kCGWindowName"] = "CREDIT-Test"
    with pytest.raises(ControlError, match="More than one"):
        desk._document_pids([8, 10])


def _health_studio(monkeypatch, pids=(7, 9)):
    from bambu_mcp import health

    desk, _, _, _ = fake_studio(monkeypatch)
    monkeypatch.setattr(slicer, "studio_gui_instances", lambda: [(pid, None) for pid in pids])
    desk._studio_pids = lambda: list(pids)
    rows = [{"kCGWindowOwnerPID": pid, "kCGWindowName": "Job"} for pid in pids]
    desk.quartz = SimpleNamespace(kCGWindowListOptionOnScreenOnly=1, kCGWindowListExcludeDesktopElements=2,
                                  kCGNullWindowID=0, CGWindowListCopyWindowInfo=lambda *_: rows)
    return health, desk, rows


def test_health_prefers_frontmost_clean_verified_document_without_modals(monkeypatch):
    health, desk, rows = _health_studio(monkeypatch, [7, 8, 9, 10, 11])
    rows[:] = [{"kCGWindowOwnerPID": 80, "kCGWindowName": "Unrelated"},
               {"kCGWindowOwnerPID": 7, "kCGWindowName": "* In progress"},
               {"kCGWindowOwnerPID": 8, "kCGWindowName": "Question", "kCGWindowLayer": 8},
               {"kCGWindowOwnerPID": 8, "kCGWindowName": "Behind a prompt"},
               {"kCGWindowOwnerPID": 10, "kCGWindowName": "Visible first"},
               {"kCGWindowOwnerPID": 9, "kCGWindowName": "Visible second"}]
    assert desk.health_pids([7, 8, 9, 10, 11, 80]) == [10, 9, 7]
    assert desk.health_pids([7, 8, 9, 11, 80]) == [9, 7]
    calls = []

    def check(pid, **kwargs):
        calls.append(pid)
        return dict(automation_allowed=True, open_project_item=True)

    monkeypatch.setattr(slicer, "gui_check", check)
    assert health._studio_window(True)["status"] == "ok" and calls == [10]
    rows.clear()
    assert health._studio_window(True)["status"] == "warn" and calls == [10]


@pytest.mark.parametrize("first, second, expected, detail", [
    ("timeout", "ok", "ok", "menu found"),
    ("-1712", "ok", "ok", "menu found"),
    ("-25204", "ok", "ok", "menu found"),
    ("timeout", "timeout", "warn", "respond in time"),
    ("timeout", "-1743", "warn", "denied"),
    ("-25211", None, "warn", "denied"),
    ("-1743", None, "warn", "denied"),
    ("-1719", "-1719", "warn", "could not be inspected"),
])
def test_read_only_health_can_try_another_document_without_overriding_denial(
        monkeypatch, first, second, expected, detail):
    health, desk, _ = _health_studio(monkeypatch)
    calls = []
    desk.ax.AXIsProcessTrusted = lambda: False

    def run(cmd, **kwargs):
        assert cmd == ["osascript", "-", str((7, 9)[len(calls)])] and kwargs["input"] == slicer._GUI_CHECK_SCRIPT
        result = (first, second)[len(calls)]
        calls.append(kwargs["timeout"])
        if result == "timeout":
            raise subprocess.TimeoutExpired(cmd, calls[-1])
        return SimpleNamespace(returncode=int(result != "ok"), stdout="ok:yes:1", stderr=result)

    monkeypatch.setattr(slicer.subprocess, "run", run)
    check = health._studio_window(True)
    assert check["status"] == expected and detail in check["detail"]
    assert calls == ([2, 2] if second else [2])


@pytest.mark.parametrize("mode", ["timeout", "-1712", "ok:no:0", "ok:yes:0"])
def test_native_health_fallback_identifies_the_probe_that_succeeded(monkeypatch, mode):
    health, _, _ = _health_studio(monkeypatch)

    def slow(*args, **kwargs):
        if mode == "timeout":
            raise subprocess.TimeoutExpired("osascript", 2)
        return SimpleNamespace(returncode=int(mode == "-1712"), stderr=mode, stdout=mode)

    monkeypatch.setattr(slicer.subprocess, "run", slow)
    result = health._studio_window(True)
    assert result["status"] == "ok" and "Accessibility found" in result["detail"]
    assert "Automation allowed" not in result["detail"]
    assert ("Automation remains unverified" in result["detail"]) == (mode in ("timeout", "-1712"))


def test_retry_only_failed_ax_field_and_restore_timeout(monkeypatch):
    desk, _, calls, _ = fake_studio(monkeypatch)
    read = desk.ax.AXUIElementCopyAttributeValue
    sequence = []

    def flaky(element, key, out):
        sequence.append(key)
        if sequence == ["AXRole", "AXWindows"]:
            return -25204, None
        return read(element, key, out)

    desk.ax.AXUIElementCopyAttributeValue = flaky
    assert [w.title for w in desk.windows()] == ["Job"]
    assert sequence == ["AXRole", "AXWindows", "AXWindows", "AXSheets", "AXTitle"]
    assert calls.count(0.) == calls.count(2.) == 5


def test_slow_ax_reads_do_not_multiply_budget(monkeypatch):
    health, desk, _ = _health_studio(monkeypatch, (7, 9, 11))
    clock = [0.]
    calls = []
    monkeypatch.setattr(health.time, "monotonic", lambda: clock[0])

    def unavailable(cmd, **kwargs):
        calls.append(cmd[-1])
        clock[0] += kwargs["timeout"]
        raise subprocess.TimeoutExpired(cmd, kwargs["timeout"])

    def slow(element, key, out):
        clock[0] += 2
        return -25204, None

    monkeypatch.setattr(slicer.subprocess, "run", unavailable)
    desk.ax.AXUIElementCopyAttributeValue = slow
    result = health._studio_window(True)
    assert result["status"] == "warn" and calls == ["7", "9"] and clock[0] == 8


def test_background_preset_inspection_matches_only_the_requested_verified_studio():
    class BridgedInt(int):
        pass
    desk = object.__new__(mac_desk.MacDesk)
    desk._studio_pids = lambda: [10, 20]
    rows = [{"kCGWindowOwnerPID": BridgedInt(pid), "kCGWindowName": "Configuration update"} for pid in (10, 20, 30)]
    desk.quartz = SimpleNamespace(kCGWindowListOptionOnScreenOnly=1, kCGWindowListExcludeDesktopElements=2,
                                  kCGNullWindowID=0, CGWindowListCopyWindowInfo=lambda *_: rows)
    with pytest.raises(ControlError, match="More than one"):
        desk.select_preset_process(None)
    assert desk.select_preset_process(30) is None
    assert desk.select_preset_process(20) == 20
    assert type(desk.select_preset_process(20)) is int
    rows[0]["kCGWindowName"] = "Configuration update copy"
    assert desk.select_preset_process(None) == 20
    rows.append(rows[1])
    with pytest.raises(ControlError, match="More than one"):
        desk.select_preset_process(20)


@pytest.mark.parametrize("case", ["wake", "healthy", "passive", "wrong_pid", "missing_context", "switched",
                                  "unbound", "hidden", "stale", "disappeared", "wrong_binary", "still_stuck",
                                  "denied", "no_focus", "bad_identity"])
def test_only_a_matching_initial_job_read_can_wake_studio(monkeypatch, case):
    _, desk, rows = _health_studio(monkeypatch, [7])
    if case != "unbound":
        desk.bind_document("Job")
    if case != "missing_context":
        desk._restore = SimpleNamespace(studio_pid=None, can_wake=lambda: case != "switched")
    wakes = []
    reads = []
    read = desk.ax.AXUIElementCopyAttributeValue

    def stalled(element, key, out):
        reads.append(key)
        if case == "bad_identity":
            return 0, "AXOther"
        if case == "stale":
            rows.clear()
        if case != "healthy" and (not wakes or case == "still_stuck"):
            return -25204, None
        return read(element, key, out)

    def activate(options):
        wakes.append(options)
        if case == "disappeared":
            rows.clear()
        return case != "denied"

    app = desk.running_app.runningApplicationsWithBundleIdentifier_(None)[0]
    app.activateWithOptions_ = activate
    app.isHidden = lambda: case == "hidden"
    app.isTerminated = lambda: False
    if case == "wrong_binary":
        app.executableURL = lambda: SimpleNamespace(path=lambda: "/fake/Studio")
    desk.running_app.runningApplicationWithProcessIdentifier_ = lambda pid: app if pid == 7 else None
    desk.ax.AXUIElementCopyAttributeValue = stalled
    monkeypatch.setattr(mac_desk.studio_focus, "_front_pid", lambda: 8 if case == "no_focus" else 7)
    if case in ("wake", "healthy"):
        assert [w.title for w in desk.action_windows(7)] == ["Job"]
        assert reads == (["AXRole"] * (3 if case == "wake" else 1)) + ["AXWindows", "AXSheets", "AXTitle"]
    else:
        with pytest.raises(ControlError):
            desk.windows() if case == "passive" else desk.action_windows(8 if case == "wrong_pid" else 7)
    assert wakes == ([2] if case in ("wake", "denied", "still_stuck", "no_focus", "disappeared") else [])
