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
    for message in (result["what_to_do"], slicer._load_in_running_studio(7, tmp_path / "Test.3mf")):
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
