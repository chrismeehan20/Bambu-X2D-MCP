"""Read-only Studio health checks using synthetic process, System Events and AX responses."""
import subprocess
from threading import Barrier
from types import SimpleNamespace

import pytest

from bambu_mcp import health, mac_desk, slicer
from bambu_mcp.control import ControlError
from test_studio_open import fake_studio


@pytest.fixture
def batch(monkeypatch):
    desk, commands, timeouts, response = fake_studio(monkeypatch)
    app = desk.ax.AXUIElementCreateApplication(7)
    bar = app["AXMenuBar"]["AXChildren"]
    response.stdout = "7\n"
    reads, scripts = [], []

    def identity(cmd, **kwargs):
        assert cmd == ["osascript", "-", "7"]
        assert kwargs["input"] == slicer._AUTOMATION_CHECK_SCRIPT
        scripts.append(kwargs["input"])
        return response

    def multiple(element, names, options, out):
        assert options == 0 and out is None
        reads.append(tuple(names))
        return 0, [element[key] for key in names]

    def forbidden(*args, **kwargs):
        pytest.fail("Background health cannot use controls, focus, capture or sequential AX reads")

    for method in ("_front", "action_windows", "picture", "click", "keys", "press"):
        monkeypatch.setattr(desk, method, forbidden)
    desk.ax.AXUIElementCopyAttributeValue = forbidden
    desk.ax.AXUIElementPerformAction = desk.ax.AXUIElementSetAttributeValue = forbidden
    desk.ax.AXUIElementCopyMultipleAttributeValues = multiple
    monkeypatch.setattr(slicer.subprocess, "run", identity)
    monkeypatch.setattr(slicer, "studio_gui_instances", lambda: [(7, None)])
    desk.health_pids = list
    return SimpleNamespace(desk=desk, ax=desk.ax, app=app, bar=bar, commands=commands,
                           response=response, scripts=scripts, reads=reads, timeouts=timeouts)


@pytest.mark.parametrize("title", slicer.OPEN_PROJECT_TITLES)
def test_system_events_only_checks_pid_and_ax_reads_siblings_concurrently(batch, title):
    batch.bar.insert(0, dict(AXRole="AXMenuBarItem", AXTitle="Edit"))
    batch.commands[0]["AXTitle"] = title
    batch.commands.append(dict(AXRole="AXMenuItem", AXTitle="Open Project copy"))
    read = batch.ax.AXUIElementCopyMultipleAttributeValues
    siblings = Barrier(2, timeout=2)

    def rendezvous(element, names, *args):
        if tuple(names) == ("AXRole", "AXTitle"):
            siblings.wait()
        return read(element, names, *args)

    batch.ax.AXUIElementCopyMultipleAttributeValues = rendezvous
    result = health._studio_window(True)
    assert result["status"] == "ok" and "Accessibility" in result["detail"]
    script, = batch.scripts
    assert "unix id" in script
    assert not any(s in script.lower() for s in ("menu", "windows", "activate", "click", "keystroke", "frontmost"))
    assert batch.reads[0] == ("AXRole", "AXWindows", "AXMenuBar")
    assert batch.reads.count(("AXRole", "AXTitle")) == 4
    assert batch.reads[-1] == ("AXRole", "AXTitle", "AXEnabled")
    assert batch.timeouts.count(0.) == len(batch.reads)


@pytest.mark.parametrize("failure", ["untrusted", "missing", "duplicate", "wrong_binary"])
def test_untrusted_or_unverified_process_never_gets_a_menu_query(batch, failure):
    if failure == "untrusted":
        batch.ax.AXIsProcessTrusted = lambda: False
    elif failure == "wrong_binary":
        app, = batch.desk.running_app.runningApplicationsWithBundleIdentifier_(None)
        app.executableURL = lambda: SimpleNamespace(path=lambda: "/unrelated/Studio")
    else:
        batch.desk._studio_pids = lambda: [] if failure == "missing" else [7, 7]
    batch.ax.AXUIElementCreateApplication = lambda *_: pytest.fail("Unverified AX target")
    if failure == "wrong_binary":
        with pytest.raises(ControlError, match="identity"):
            batch.desk.open_project_menu(7)
    else:
        assert batch.desk.open_project_menu(7) == (0, False)
    assert not batch.reads


@pytest.mark.parametrize("reply", ["-1743", "-25211", "8", "7 extra", "", "timeout"])
def test_system_events_must_verify_the_exact_process_before_ax(batch, monkeypatch, reply):
    if reply == "timeout":
        def stalled(*args, **kwargs):
            raise subprocess.TimeoutExpired("osascript", 2)
        monkeypatch.setattr(slicer.subprocess, "run", stalled)
    elif reply.startswith("-"):
        batch.response.returncode, batch.response.stderr = 1, reply
    else:
        batch.response.stdout = reply
    result = slicer.gui_check(7)
    assert result["automation_allowed"] is (False if reply.startswith("-") else None)
    assert not result["open_project_item"] and not batch.reads


@pytest.mark.parametrize("failure", [
    "no_file", "two_files", "no_menu", "two_menus", "wrong_menu", "no_command", "two_commands",
    "renamed", "disabled", "error_value", "wrong_role", "empty_windows", "not_application", "too_many",
])
def test_only_a_unique_enabled_open_project_command_succeeds(batch, failure):
    file, = batch.bar
    menu, = file["AXChildren"]
    command, = batch.commands
    if failure == "no_file":
        batch.bar.clear()
    elif failure == "two_files":
        batch.bar.append(file.copy())
    elif failure == "no_menu":
        file["AXChildren"].clear()
    elif failure == "two_menus":
        file["AXChildren"].append(menu.copy())
    elif failure == "wrong_menu":
        menu["AXRole"] = "AXGroup"
    elif failure == "no_command":
        batch.commands.clear()
    elif failure == "two_commands":
        batch.commands.append(dict(command, AXTitle="Open Project…"))
    elif failure == "renamed":
        command["AXTitle"] = "Open Project copy"
    elif failure in ("disabled", "error_value"):
        # Some per-attribute errors come back as truthy AXValue objects.
        command["AXEnabled"] = False if failure == "disabled" else object()
    elif failure == "wrong_role":
        command["AXRole"] = "AXButton"
    elif failure == "empty_windows":
        batch.app["AXWindows"].clear()
    elif failure == "not_application":
        batch.app["AXRole"] = "AXGroup"
    elif failure == "too_many":
        batch.commands.extend(dict(command, AXTitle="Other") for _ in range(100))
    result = health._studio_window(True)
    assert result["status"] == "warn" and "denied" not in result["detail"]


def test_menu_read_rechecks_process_identity(batch):
    ids = iter(([7], []))
    batch.desk._studio_pids = lambda: next(ids)
    assert batch.desk.open_project_menu(7) == (1, False)
    assert batch.reads[-1] == ("AXRole", "AXTitle", "AXEnabled")


@pytest.mark.parametrize("reply", [(-25205, None), (0, None), (0, ["AXApplication"])])
def test_failed_or_truncated_batch_is_not_evidence_of_readiness(batch, reply):
    batch.ax.AXUIElementCopyMultipleAttributeValues = lambda *_: reply
    assert health._studio_window(True)["status"] == "warn"
    assert batch.timeouts[-1] == 0.


def test_ax_timeout_uses_only_remaining_budget_and_resets_timeout(batch, monkeypatch):
    clock = [1.]
    monkeypatch.setattr(mac_desk.time, "monotonic", lambda: clock[0])

    def stalled(*args):
        clock[0] += batch.timeouts[-1]
        return -25204, None

    batch.ax.AXUIElementCopyMultipleAttributeValues = stalled
    result = slicer.gui_check(7, deadline=3.5)
    assert result["automation_allowed"] is True and result["menu_timeout"] is True
    assert not result["open_project_item"]
    assert batch.timeouts == [2., 0., .5, 0.] and clock[0] == 3.5


def test_expired_budget_blocks_system_events_and_ax(batch, monkeypatch):
    monkeypatch.setattr(mac_desk.time, "monotonic", lambda: 1.)
    assert slicer.gui_check(7, deadline=1.)["timed_out"]
    assert not batch.scripts and not batch.reads


@pytest.mark.parametrize("missing", [1, 2, 3, 4])
def test_transient_empty_app_registry_is_rechecked_without_input(batch, monkeypatch, missing):
    app, = batch.desk.running_app.runningApplicationsWithBundleIdentifier_(None)
    calls, waits = [], []

    def lookup(bundle):
        calls.append(bundle)
        return [] if len(calls) <= missing else [app]

    batch.desk.running_app.runningApplicationsWithBundleIdentifier_ = lookup
    monkeypatch.setattr(mac_desk.time, "sleep", waits.append)
    result = slicer.gui_check(7)
    assert bool(result["open_project_item"]) == (missing <= 3)
    assert waits == [.05, .10, .15][:missing] and len(batch.scripts) == 1
    assert bool(batch.reads) == (missing <= 3)


def test_registry_retry_does_not_accept_a_replacement_process(batch, monkeypatch):
    app, = batch.desk.running_app.runningApplicationsWithBundleIdentifier_(None)
    app.processIdentifier = lambda: 123
    rows = iter([[], [app]])
    batch.desk.running_app.runningApplicationsWithBundleIdentifier_ = lambda _: next(rows)
    monkeypatch.setattr(mac_desk.time, "sleep", lambda _: None)
    assert not slicer.gui_check(7)["open_project_item"]
    assert not batch.reads


@pytest.fixture
def printing(batch, monkeypatch):
    from bambu_mcp import studio_focus
    row = {"kCGWindowOwnerPID": 7, "kCGWindowLayer": 0, "kCGWindowNumber": 123,
           "kCGWindowBounds": {"Width": 800, "Height": 600}, "kCGWindowName": "ABCDEF-Test.gcode - Bambu Studio"}
    rows = [row]
    batch.desk.quartz = SimpleNamespace(kCGWindowListOptionOnScreenOnly=1, kCGWindowListExcludeDesktopElements=2,
                                        kCGNullWindowID=0, CGWindowListCopyWindowInfo=lambda *_: rows)
    monkeypatch.setattr(studio_focus, "_front_pid", lambda: 91)
    report = dict(model="X2D", state="RUNNING", identity_verified=True, job="ABCDEF-Test")
    permissions = dict(accessibility=True, screen_recording=True)

    def busy(*args):
        return -25204, None

    batch.ax.AXUIElementCopyMultipleAttributeValues = busy
    return SimpleNamespace(row=row, rows=rows, report=report, permissions=permissions, focus=studio_focus,
                           check=lambda: health._studio_window(True, report=report, permissions=permissions))


def test_running_preview_and_menu_readiness_are_separate(printing, tmp_path):
    result = printing.check()
    assert result["status"] == "skipped" and result["menu_verified"] is False and result["active_job_visible"]
    assert "unverified" in result["detail"]
    summary = health._finish([result], {"studio": "test"}, tmp_path)
    assert summary["capabilities"]["studio_window"] == "skipped"
    assert not health.load_baseline(tmp_path)


@pytest.mark.parametrize("condition", [
    "wrong_job", "similar_job", "unverified", "other_printer", "idle", "paused", "foreground", "unknown_focus",
    "minimized", "modal", "extra", "no_layer", "no_bounds", "no_id", "edited", "hidden", "changed", "no_ax",
    "no_recording", "denied", "unreadable_title", "multiple_instances",
])
def test_menu_timeout_is_not_deferred_for_inconclusive_or_unrelated_windows(batch, printing, condition, monkeypatch):
    p = printing
    if condition == "wrong_job":
        p.report["job"] = "UVWXYZ-Other"
    elif condition == "similar_job":
        p.report["job"] = "ABCDEF-Test-2"
    elif condition == "unverified":
        p.report["identity_verified"] = False
    elif condition == "other_printer":
        p.report["model"] = "other"
    elif condition in ("idle", "paused"):
        p.report["state"] = condition.upper()
    elif condition in ("foreground", "unknown_focus"):
        monkeypatch.setattr(p.focus, "_front_pid", lambda: 7 if condition == "foreground" else None)
    elif condition == "minimized":
        p.rows.clear()
    elif condition == "modal":
        p.row["kCGWindowLayer"] = 8
    elif condition == "extra":
        p.rows.append(dict(p.row, kCGWindowLayer=8))
    elif condition == "no_layer":
        p.row.pop("kCGWindowLayer")
    elif condition == "no_bounds":
        p.row.pop("kCGWindowBounds")
    elif condition == "no_id":
        p.row.pop("kCGWindowNumber")
    elif condition == "edited":
        p.row["kCGWindowName"] = "* ABCDEF-Test.gcode"
    elif condition == "hidden":
        p.row["kCGWindowAlpha"] = 0
    elif condition == "changed":
        def changed(*args):
            p.row["kCGWindowNumber"] = 234
            return -25204, None
        batch.ax.AXUIElementCopyMultipleAttributeValues = changed
    elif condition in ("no_ax", "no_recording"):
        p.permissions["accessibility" if condition == "no_ax" else "screen_recording"] = False
    elif condition == "denied":
        batch.response.returncode = 1
        batch.response.stderr = "-1743"
    elif condition == "unreadable_title":
        p.row["kCGWindowName"] = ""
    elif condition == "multiple_instances":
        monkeypatch.setattr(slicer, "studio_gui_instances", lambda: [(7, None), (8, None)])
        batch.desk.health_pids = lambda _: [7]
    result = p.check()
    assert result["status"] == "warn" and "active_job_visible" not in result
    if condition == "denied":
        assert "denied" in result["detail"]
