"""CLI diagnostics for the calling process, without a network, UI or macOS prompts."""
import sys
from types import SimpleNamespace

import pytest

from bambu_mcp import connection, health, mac_app, mac_desk, mac_permissions, server, setup_cli


@pytest.mark.parametrize("status,owner,ax,screen,code", [
    ("ok", "Bambu X2D Connector", True, True, 0),
    ("missing", "Claude", False, True, 2),
    ("unavailable", None, True, None, 2),
    ("skipped", None, None, None, 2),
])
def test_permissions_only_never_runs_health_or_connects(monkeypatch, capsys, status, owner, ax, screen, code):
    monkeypatch.setattr(sys, "argv", ["run_server.py", "--check-permissions"])
    monkeypatch.setattr(server, "_config", lambda: {"allow_gui": status != "skipped"})
    monkeypatch.setattr(server, "_health", lambda *_: pytest.fail("full health check"))
    monkeypatch.setattr(connection, "status", lambda *_: pytest.fail("printer request"))
    monkeypatch.setattr(connection, "camera", lambda *_: pytest.fail("camera request"))
    monkeypatch.setattr(health, "_studio_window", lambda *_: pytest.fail("Apple Event"))

    def check(enabled):
        assert enabled == (status != "skipped")
        return {"status": status, "owner": owner, "accessibility": ax, "screen_recording": screen}

    monkeypatch.setattr(health, "_studio_permissions", check)
    with pytest.raises(SystemExit) as done:
        server.main()
    assert done.value.code == code
    text = capsys.readouterr().out
    if status == "skipped":
        assert "allow_gui" in text
    else:
        assert (owner or "unverified program") in text
        assert "Accessibility" in text and "Screen & System Audio Recording" in text
        assert ("missing" in text) == (status == "missing")
        assert ("unknown" in text) == (status == "unavailable")


def test_cli_shows_permissions_without_changing_diagnostic_severity(capsys):
    check = {"status": "missing", "owner": "Test App", "accessibility": True, "screen_recording": False}
    assert setup_cli.report({"checks": [], "studio_permissions": check, "overall": "ok"}) == 0
    assert "Studio permissions for Test App" in capsys.readouterr().out


@pytest.mark.parametrize("case,code", [
    ("allowed", 0), ("disabled", 2), ("unknown", 2), ("wrong-owner", 1),
    ("wrong-path", 1), ("unverified", 1), ("grant", 0), ("deny", 2), ("error", 1),
])
@pytest.mark.parametrize("key", ["screen_recording", "accessibility"])
def test_request_targets_verified_launcher_only(monkeypatch, tmp_path, capsys, case, code, key):
    monkeypatch.setattr(sys, "argv", ["run_server.py", "--request-" + key.replace("_", "-")])
    monkeypatch.setattr(server, "_config", lambda: {"allow_gui": case != "disabled"})
    monkeypatch.setattr(server, "_health", lambda *_: pytest.fail("full health check"))
    monkeypatch.setattr(health, "_studio_window", lambda *_: pytest.fail("Studio request"))
    monkeypatch.setattr(connection, "status", lambda *_: pytest.fail("printer request"))
    monkeypatch.setattr(connection, "camera", lambda *_: pytest.fail("camera request"))
    app = tmp_path / f"{mac_app.NAME}.app"
    calls = []

    def check(enabled):
        assert enabled == (case != "disabled")
        calls.append("probe")
        owner = "Terminal" if case == "wrong-owner" else mac_app.NAME
        allowed = case == "allowed" or (case == "grant" and "request" in calls)
        if case in ("disabled", "unknown"):
            allowed = None
        status = {"disabled": "skipped", "unknown": "unavailable"}.get(case, "ok" if allowed else "missing")
        result = {"status": status, "owner": owner, "accessibility": True, "screen_recording": True}
        result[key] = allowed
        return result

    def verify(home):
        assert home == connection.HOME
        if case == "unverified":
            raise mac_app.BuildError("Incomplete launcher")
        return app

    def request():
        calls.append("request")
        if case == "error":
            raise OSError()
        return True  # Recheck the actual permission even when this succeeds.

    actual = tmp_path / "other" / app.name if case == "wrong-path" else app
    monkeypatch.setattr(health, "_studio_permissions", check)
    monkeypatch.setattr(mac_app, "existing", verify)
    monkeypatch.setattr(mac_permissions, "permission_holder", lambda: mac_app.command(actual)[0])
    def ask_ax(options):
        assert options == {"prompt": True}
        return request()

    def wrong_api(*_):
        pytest.fail("requested an unrelated permission")

    quartz = SimpleNamespace(CGRequestScreenCaptureAccess=request if key == "screen_recording" else wrong_api)
    ax = SimpleNamespace(AXIsProcessTrustedWithOptions=ask_ax if key == "accessibility" else wrong_api,
                         kAXTrustedCheckOptionPrompt="prompt")
    monkeypatch.setattr(mac_desk, "MacDesk", lambda: SimpleNamespace(quartz=quartz, ax=ax))
    with pytest.raises(SystemExit) as done:
        server.main()
    assert done.value.code == code
    out = capsys.readouterr().out
    if case in ("grant", "deny"):
        assert calls == ["probe", "request", "probe"]
        assert out.count("Studio permissions for") == 2
        assert ("quit and reopen" in out) == (case == "deny")
    else:
        assert calls == (["probe", "request"] if case == "error" else ["probe"])


@pytest.mark.parametrize("args", [
    ["--request"], ["--check-permissions", "--request-screen-recording"], ["--request-screen-recording", "--camera"],
    ["--request-accessibility", "--request-screen-recording"], ["--request-accessibility", "--check"],
])
def test_screen_request_must_be_explicit_and_standalone(monkeypatch, args):
    monkeypatch.setattr(sys, "argv", ["run_server.py", *args])
    monkeypatch.setattr(server, "_config", lambda: pytest.fail("invalid args must abort before checking permissions"))
    with pytest.raises(SystemExit) as done:
        server.main()
    assert done.value.code == 2


def test_loaded_version_is_stable_during_an_upgrade(tmp_path, monkeypatch):
    with monkeypatch.context() as m:
        m.setattr(connection, "HOME", tmp_path)
        metadata = tmp_path / "pyproject.toml"
        metadata.write_text('[project]\nversion = "0.0.1"')
        connection.version.cache_clear()
        try:
            assert connection.version() == "0.0.1"
            metadata.write_text('[project]\nversion = "0.0.2"')
            assert connection.version() == "0.0.1"
        finally:
            connection.version.cache_clear()
