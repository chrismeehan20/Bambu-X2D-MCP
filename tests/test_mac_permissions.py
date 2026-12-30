"""Synthetic responsibility lookups and denials. No permission changes or real apps."""
from types import SimpleNamespace

import pytest

from bambu_mcp import connection, health, mac_desk, mac_permissions as permissions, slicer

PROGRAM = "/Users/sample/Library/Application Support/Bambu X2D Connector.app/Contents/MacOS/Bambu X2D Connector"


@pytest.mark.parametrize("case", ["normal", "unsupported", "missing_symbol", "bad_pid", "switched", "error", "empty",
                                  "invalid", "too_long", "relative", "control"])
def test_responsibility_lookup(monkeypatch, case):
    monkeypatch.setattr(permissions, "sys", SimpleNamespace(platform="linux" if case == "unsupported" else "darwin"))
    pids = iter([0 if case == "bad_pid" else 7, 8 if case == "switched" else 7])

    def path_of(pid, target, size):
        assert pid == 7
        if case == "error":
            raise OSError("private diagnostic")
        target.value = {"relative": b"example", "empty": b"", "invalid": b"/tmp/\xff",
                        "control": b"/tmp/bad\nname"}.get(case, PROGRAM.encode())
        return size if case == "too_long" else len(target.value)

    def load(_):
        assert case != "unsupported"
        if case == "missing_symbol":
            return SimpleNamespace()
        return SimpleNamespace(responsibility_get_pid_responsible_for_pid=lambda pid: next(pids), proc_pidpath=path_of)

    monkeypatch.setattr(permissions.ctypes, "CDLL", load)
    assert permissions.permission_holder() == (PROGRAM if case == "normal" else None)


def test_no_interpreter_guess_when_lookup_fails(monkeypatch):
    monkeypatch.setattr(permissions, "permission_holder", lambda: None)
    text = permissions.advice("Accessibility", missing=True)
    assert "Accessibility" in text and "Could not identify" in text
    assert not any(term in text for term in ("Python", "python", "Turn on", "click +"))


def test_path_only_for_a_confirmed_missing_permission(monkeypatch):
    monkeypatch.setenv("HOME", "/Users/sample")
    monkeypatch.setattr(permissions, "permission_holder", lambda: PROGRAM)
    text = permissions.advice("Accessibility", missing=True)
    assert "Turn on Bambu X2D Connector under" in text
    assert text.endswith("~/Library/Application Support/Bambu X2D Connector.app.")
    assert "sample" not in text


@pytest.mark.parametrize("error,pane", [("-1743", "Automation"), ("-25211", "Accessibility")])
def test_studio_denial_names_owner_in_health_and_file_open(monkeypatch, tmp_path, error, pane):
    monkeypatch.setattr(permissions, "permission_holder", lambda: PROGRAM)
    monkeypatch.setattr(mac_desk, "MacDesk", lambda: SimpleNamespace(health_pids=list))
    monkeypatch.setattr(slicer, "studio_gui_instances", lambda: [(7, None)])
    response = SimpleNamespace(returncode=1, stdout="", stderr=error)
    monkeypatch.setattr(slicer.subprocess, "run", lambda *a, **kwargs: response)
    result = health._studio_window(True)
    assert result["status"] == "warn" and "denied" in result["detail"]
    for message in (result["what_to_do"], slicer._load_in_running_studio(7, tmp_path / "Test.3mf", "Previous document")):
        assert "Bambu X2D Connector" in message and pane in message
        assert ("System Events" in message) == (pane == "Automation")
        assert "/Users/" not in message and "Turn on" not in message


def test_network_diagnostics_are_conditional_even_if_status_failed(monkeypatch, tmp_path):
    monkeypatch.setattr(permissions, "permission_holder", lambda: PROGRAM)
    hint = connection._why_unreachable("192.0.2.1", TimeoutError("timed out"))
    assert "may be blocking" in hint

    def unavailable(*args):
        raise OSError("private diagnostic")

    monkeypatch.setattr(slicer, "BAMBU", tmp_path / "missing")
    monkeypatch.setattr(slicer, "studio_version", lambda: "test")
    monkeypatch.setattr(health.profiles, "PresetLibrary", lambda *_: None)
    monkeypatch.setattr(connection, "status", unavailable)
    config = tmp_path / "config.json"
    config.write_text('{"allow_control": true}')
    result = health.run(config, tmp_path)
    assert result["capabilities"]["printer_control"] == "skipped"
    check = next(c for c in result["checks"] if c["check"] == "printer_status")
    assert check["status"] == "fail" and "private diagnostic" not in str(check)
    for text in (hint, check["what_to_do"]):
        assert "Local Network" in text and "Bambu X2D Connector" in text
        assert "/Users/" not in text and "Turn on" not in text


@pytest.mark.parametrize("ax,screen,status", [
    (True, True, "ok"), (True, False, "missing"), (False, True, "missing"),
    (False, False, "missing"), (None, True, "unavailable"), (False, None, "unavailable")])
def test_studio_preflight_uses_independent_native_reads_only(monkeypatch, ax, screen, status):
    monkeypatch.setattr(health, "sys", SimpleNamespace(platform="darwin"))
    monkeypatch.setattr(permissions, "permission_holder", lambda: PROGRAM)

    def read_ax():
        if ax is None:
            raise RuntimeError("private diagnostic")
        return ax

    quartz = SimpleNamespace(CGRequestScreenCaptureAccess=lambda: pytest.fail("permission prompt"))
    if screen is not None:
        quartz.CGPreflightScreenCaptureAccess = lambda: screen
    desk = SimpleNamespace(ax=SimpleNamespace(AXIsProcessTrusted=read_ax), quartz=quartz)
    monkeypatch.setattr(mac_desk, "MacDesk", lambda: desk)
    monkeypatch.setattr(slicer, "studio_gui_instances", lambda: pytest.fail("Automation"))
    monkeypatch.setattr(connection, "status", lambda _: pytest.fail("network"))
    result = health._studio_permissions(True)
    assert result == {"owner": "Bambu X2D Connector", "accessibility": ax, "screen_recording": screen, "status": status}
    assert "/Users/" not in str(result)


@pytest.mark.parametrize("platform,enabled", [("darwin", False), ("linux", True)])
def test_skipped_preflight_avoids_all_native_apis(monkeypatch, platform, enabled):
    monkeypatch.setattr(health, "sys", SimpleNamespace(platform=platform))
    monkeypatch.setattr(permissions, "permission_holder", lambda: pytest.fail("identity lookup"))
    monkeypatch.setattr(mac_desk, "MacDesk", lambda: pytest.fail("native probe"))
    assert health._studio_permissions(enabled) == {
        "status": "skipped", "owner": None, "accessibility": None, "screen_recording": None}


def test_unknown_owner_or_missing_native_support_never_prompts(monkeypatch):
    monkeypatch.setattr(health, "sys", SimpleNamespace(platform="darwin"))
    monkeypatch.setattr(permissions, "permission_holder", lambda: None)

    def unavailable():
        raise ImportError("private diagnostic")

    monkeypatch.setattr(mac_desk, "MacDesk", unavailable)
    result = health._studio_permissions(True)
    assert result == {"status": "unavailable", "owner": None, "accessibility": None, "screen_recording": None}
    control = health._control({"only_bambu_apps_may_control": True}, True, permissions=result)
    assert control["status"] == "fail" and "Turn on" not in str(control) and "private diagnostic" not in str(control)


@pytest.mark.parametrize("route", ["offline", "direct", "regular", "disabled"])
def test_offline_permissions_visible_but_only_required_for_studio_control(monkeypatch, tmp_path, route):
    monkeypatch.setattr(health, "sys", SimpleNamespace(platform="darwin"))
    monkeypatch.setattr(permissions, "permission_holder", lambda: "/usr/local/bin/claude")
    calls = []
    desk = SimpleNamespace(ax=SimpleNamespace(AXIsProcessTrusted=lambda: False),
                           quartz=SimpleNamespace(CGPreflightScreenCaptureAccess=lambda: True))
    monkeypatch.setattr(mac_desk, "MacDesk", lambda: calls.append(True) or desk)
    monkeypatch.setattr(slicer, "studio_gui_instances", lambda: [])
    monkeypatch.setattr(slicer, "BAMBU", tmp_path / "missing")
    monkeypatch.setattr(slicer, "studio_version", lambda: "test")
    monkeypatch.setattr(health.profiles, "PresetLibrary", lambda *_: None)

    def status(config):
        if route == "offline":
            raise connection.ConfigurationError("offline")
        nozzle = {"diameter_mm": 0.4, "flow": "standard"}
        return {"nozzles": {"main": nozzle, "auxiliary": nozzle},
                "only_bambu_apps_may_control": route == "regular", "usb_drive": True}

    monkeypatch.setattr(connection, "status", status)
    config = tmp_path / "config.json"
    config.write_text('{"allow_control": false}' if route == "disabled" else '{"allow_control": true}')
    result = health.run(config, tmp_path, include_gui=True)
    assert calls == [True]
    assert result["studio_permissions"] == {
        "owner": "claude", "accessibility": False, "screen_recording": True, "status": "missing"}
    assert result["capabilities"]["printer_control"] == {
        "offline": "skipped", "regular": "warn", "direct": "ok", "disabled": "skipped"}[route]
    assert ("Turn on claude" in str(result)) == (route == "regular")
