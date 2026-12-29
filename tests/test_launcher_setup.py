"""Only temporary registrations. No real client commands, permissions or app bundles."""
import json
from types import SimpleNamespace

import pytest

from bambu_mcp import mac_app, setup_cli as setup
from test_connection import config, modify


@pytest.fixture
def clients(tmp_path, monkeypatch):
    monkeypatch.setattr(setup, "sys", SimpleNamespace(platform="darwin"))
    monkeypatch.setattr(setup, "HOME", tmp_path)
    monkeypatch.setattr(setup, "COMMAND", [str(tmp_path / ".venv/bin/python"), str(tmp_path / "run_server.py")])
    monkeypatch.setattr(setup, "CLAUDE_CONFIG", tmp_path / "desktop.json")
    monkeypatch.setattr(setup, "CLAUDE_CODE_CONFIG", tmp_path / "code.json")
    monkeypatch.setattr(setup, "CODEX_CONFIG", tmp_path / "codex.toml")
    monkeypatch.setattr(setup.connection, "at_terminal", lambda: True)
    monkeypatch.setattr(setup, "_ask", lambda *_: True)
    monkeypatch.setattr(setup.shutil, "which", lambda tool: tool)
    monkeypatch.setattr(mac_app, "build", lambda home: home / "Fake Launcher.app")
    calls = []

    def get_only(command, **kwargs):
        assert command[1:3] == ["mcp", "get"], "unexpected registration change"
        calls.append(command)
        return SimpleNamespace(returncode=0, stdout="reformatted client output", stderr="")

    monkeypatch.setattr(setup.subprocess, "run", get_only)
    return calls


def test_launcher_migration_only_updates_desktop_command_and_args(config, clients, capsys):
    modify(config, allow_control=False)
    before = setup.COMMAND.copy()
    path = setup.CLAUDE_CONFIG
    desktop = {"command": before[0], "args": before[1:], "env": {"BAMBU_MCP_HOME": "/example/desktop"}}
    original = json.dumps({"theme": "dark", "mcpServers": {setup.NAME: desktop, "other": {"command": "other"}}})
    path.write_text(original)
    codex = f'''[mcp_servers.bambu-x2d]
command = {json.dumps(before[0])}
args = {json.dumps(before[1:])}
disabled_tools = ["start_print", "change_filament"]
tool_timeout_sec = 377
startup_timeout_sec = 40
[mcp_servers.bambu-x2d.env]
BAMBU_MCP_HOME = "/example/codex"
'''
    code = json.dumps({"mcpServers": {setup.NAME: {**desktop, "type": "stdio"}}})
    setup.CLAUDE_CODE_CONFIG.write_text(code)
    setup.CODEX_CONFIG.write_text(codex)
    for _ in range(2):
        assert setup.run(config, lambda _: {"checks": [], "overall": "ok"}) == 0
        assert setup.CLAUDE_CODE_CONFIG.read_text() == code and setup.CODEX_CONFIG.read_text() == codex
        assert setup.COMMAND == before
    expected = json.loads(original)
    app = mac_app.command(mac_app.build(setup.HOME))[0]
    expected["mcpServers"][setup.NAME].update(command=app, args=[])
    assert json.loads(path.read_text()) == expected
    assert [p.read_text() for p in path.parent.glob("desktop.backup-*.json")] == [original]
    assert [args[0] for args in clients] == ["claude", "codex"] * 2
    output = capsys.readouterr().out
    assert app in output and "Registered" in output and "already added" in output and "health_check" in output


def test_declined_migration_distinguishes_a_build_from_registration(clients, monkeypatch, capsys):
    path = setup.CLAUDE_CONFIG
    old = json.dumps({"mcpServers": {setup.NAME: {"command": "old", "args": ["existing"]}}})
    path.write_text(old)
    answers = iter([True, False])
    monkeypatch.setattr(setup, "_ask", lambda *_: next(answers))
    assert setup.add_to_claude_app(path, True)
    output = capsys.readouterr().out
    assert "Verified launcher" in output and "Skipped replacement" in output and "Registered" not in output
    assert path.read_text() == old


@pytest.mark.parametrize("existing", [True, False])
def test_failed_launcher_preserves_existing_registration_or_offers_python(clients, monkeypatch, existing, capsys):
    path = setup.CLAUDE_CONFIG
    old = json.dumps({"mcpServers": {setup.NAME: {"command": "previous app", "args": []}}})
    if existing:
        path.write_text(old)

    def fail(_):
        raise mac_app.BuildError("Signature check failed")

    monkeypatch.setattr(mac_app, "build", fail)
    assert setup.add_to_claude_app(path, True) is not existing
    if existing:
        assert path.read_text() == old
    else:
        assert json.loads(path.read_text())["mcpServers"][setup.NAME] == {
            "command": setup.COMMAND[0], "args": setup.COMMAND[1:]}
    assert "Signature check failed" in capsys.readouterr().out


@pytest.mark.parametrize("tool", ["claude", "codex"])
@pytest.mark.parametrize("name", [setup.NAME, setup.NAME + "-new"])
def test_never_remove_a_custom_cli_entry_even_if_the_user_accepts_migration(clients, tool, name):
    if tool == "codex":
        path = setup.CODEX_CONFIG
        path.write_text(f'[mcp_servers.bambu-x2d]\ncommand = "old"\n'
                        + (f'[mcp_servers.{name}]\ncommand = "other"\n' if name != setup.NAME else "")
                        + 'disabled_tools = ["start_print"]\n')
    else:
        path = setup.CLAUDE_CODE_CONFIG
        entries = {setup.NAME: {"command": "old"}}
        entries[name] = {"command": "other", "type": "stdio", "env": {"BAMBU_MCP_HOME": "/example/code"}}
        path.write_text(json.dumps({"mcpServers": entries}))
    before = path.read_text()
    assert not setup.add_to_cli(tool, tool, [])
    assert clients[-1][-1] == name and path.read_text() == before


def test_registration_appearing_during_prompt_is_left_alone(clients, monkeypatch):
    path = setup.CODEX_CONFIG
    added = '[mcp_servers.bambu-x2d]\ncommand = "new"\ndisabled_tools = ["start_print"]\n'

    def ask(*_):
        path.write_text(added)
        return True

    def get(command, **kwargs):
        assert command[2] == "get", "must not overwrite the new entry"
        return SimpleNamespace(returncode=1)

    monkeypatch.setattr(setup.subprocess, "run", get)
    monkeypatch.setattr(setup, "_ask", ask)
    assert not setup.add_to_cli("codex", "Codex", [])
    assert path.read_text() == added
