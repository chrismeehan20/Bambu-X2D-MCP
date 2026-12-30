"""Exercise in-place upgrades with isolated client settings and a stand-in dependency installer."""
import json
import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from bambu_mcp import mac_app, setup_cli as setup

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def install(tmp_path, monkeypatch):
    home = tmp_path / "in place"
    home.mkdir()
    monkeypatch.setattr(setup, "HOME", home)
    monkeypatch.setattr(setup, "COMMAND", [str(home / ".venv/bin/python"), str(home / "run_server.py")])
    monkeypatch.setattr(setup, "CLAUDE_CONFIG", tmp_path / "desktop.json")
    app = tmp_path / (mac_app.NAME + ".app")
    executable = Path(mac_app.command(app)[0])
    executable.parent.mkdir(parents=True)
    executable.write_bytes(b"original")
    entry = {"command": str(executable), "args": [], "env": {"OTHER": "keep"}}
    setup.CLAUDE_CONFIG.write_text(json.dumps({"mcpServers": {setup.NAME: entry}}))
    events = []

    def verify(folder):
        assert folder == home
        events.append("verify")
        return app

    def sync(command, *, cwd, check, stdin, env):
        assert command == ["uv", "sync", "--frozen", "--no-dev", "--quiet"]
        assert cwd == home and check and stdin == subprocess.DEVNULL
        assert Path(env["UV_PROJECT_ENVIRONMENT"]) == home / ".venv"
        events.append("sync")

    def forbidden(*args, **kwargs):
        pytest.fail("Unexpected setup, prompt, build or write")

    monkeypatch.setattr(mac_app, "existing", verify)
    monkeypatch.setattr(mac_app, "build", forbidden)
    monkeypatch.setattr(setup, "_ask", forbidden)
    monkeypatch.setattr(setup, "_write", forbidden)
    monkeypatch.setattr(setup, "run", forbidden)
    monkeypatch.setattr(setup.subprocess, "run", sync)
    return executable, events


def test_same_signed_launcher_remains_registered_without_a_prompt(install):
    exe, events = install
    old = setup.CLAUDE_CONFIG.read_bytes()
    inode = exe.stat().st_ino
    assert setup.upgrade() == 0
    assert events == ["verify", "sync", "verify"]
    assert setup.add_to_claude_app(setup.CLAUDE_CONFIG, offer_launcher=True)
    assert events[-2:] == ["verify", "verify"]
    assert setup.CLAUDE_CONFIG.read_bytes() == old and exe.stat().st_ino == inode


@pytest.mark.parametrize("case", ["missing", "python"])
def test_does_not_create_a_desktop_registration(install, case):
    _, events = install
    path = setup.CLAUDE_CONFIG
    if case == "missing":
        path.unlink()
    else:
        entry = {"command": setup.COMMAND[0], "args": setup.COMMAND[1:]}
        path.write_text(json.dumps({"mcpServers": {setup.NAME: entry}}))
    original = path.read_bytes() if path.exists() else None
    assert setup.upgrade() == 0 and events == ["sync"]
    assert (path.read_bytes() if path.exists() else None) == original


@pytest.mark.parametrize("case", ["bad-signature", "other-launcher", "bad-settings", "link"])
def test_upgrade_stops_before_sync_if_it_cannot_verify_the_app(install, monkeypatch, case, capsys):
    _, events = install
    path = setup.CLAUDE_CONFIG
    if case == "bad-signature":
        def broken(_):
            raise mac_app.BuildError("Signature check failed")
        monkeypatch.setattr(mac_app, "existing", broken)
    elif case == "other-launcher":
        path.write_text(json.dumps({"mcpServers": {setup.NAME: {"command": "/other/app"}}}))
    elif case == "bad-settings":
        path.write_text("{broken")
    else:
        path.symlink_to(path.rename(path.with_suffix(".saved")))
    before = path.read_bytes()
    assert setup.upgrade() == 1
    assert "sync" not in events and path.read_bytes() == before
    assert "bash setup.sh" in capsys.readouterr().err


@pytest.mark.parametrize("case", ["signature", "binary", "entry", "sync-error"])
def test_upgrade_detects_external_changes_and_failed_sync(install, monkeypatch, case, capsys):
    exe, _ = install

    def sync(*args, **kwargs):
        if case == "signature":
            def broken(_):
                raise mac_app.BuildError("Invalid signature after sync")
            monkeypatch.setattr(mac_app, "existing", broken)
        elif case == "binary":
            exe.write_bytes(b"changed")
        elif case == "entry":
            setup.CLAUDE_CONFIG.write_text("{}")
        else:
            raise subprocess.CalledProcessError(1, args[0])

    monkeypatch.setattr(setup.subprocess, "run", sync)
    assert setup.upgrade() == 1
    result = capsys.readouterr()
    assert "Upgrade stopped" in result.err and "updated" not in result.out


def test_shell_upgrade_skips_setup_and_handles_invalid_arguments(tmp_path):
    folder = tmp_path / "installed copy"
    (folder / ".venv/bin").mkdir(parents=True)
    shutil.copy(ROOT / "setup.sh", folder)
    shutil.copytree(ROOT / "src", folder / "src")
    tool = folder / "uv"
    tool.write_text('#!/bin/sh\nprintf "%s" "$*" > sync-arguments\n')
    tool.chmod(0o700)
    interpreter = folder / ".venv/bin/python"
    interpreter.write_text(f'#!/bin/sh\nexec {shlex.quote(sys.executable)} "$@"\n')
    interpreter.chmod(0o700)
    env = dict(os.environ, PATH=str(folder) + os.pathsep + os.environ["PATH"], HOME=str(tmp_path / "user"))

    def invoke(*args):
        return subprocess.run(["bash", str(folder / "setup.sh"), *args], cwd=tmp_path, env=env, timeout=20,
                              stdin=subprocess.DEVNULL, capture_output=True, text=True)

    config = folder / "config.json"
    assert invoke("--upgrade").returncode and not config.exists()
    config.write_text('{"allow_control":false}')
    assert invoke("--upgrad").returncode and invoke("--upgrade", "other").returncode
    assert not (folder / "sync-arguments").exists()
    result = invoke("--upgrade")
    assert result.returncode == 0, result.stderr
    assert (folder / "sync-arguments").read_text() == "sync --frozen --no-dev --quiet"
    assert config.read_text() == '{"allow_control":false}'
    assert not (folder / "projects").exists()
