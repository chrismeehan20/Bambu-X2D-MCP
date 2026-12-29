import plistlib
import signal
import subprocess
import sys
from pathlib import Path

import pytest

from bambu_mcp import mac_app, setup_cli

CC = Path("/usr/bin/cc")
needs_cc = pytest.mark.skipif(not CC.exists(), reason="no C compiler")


@pytest.fixture
def home(tmp_path, monkeypatch):
    """A folder whose name needs quoting, with a stand-in server and signing tools."""
    folder = tmp_path / 'My "X2D" é folder'
    (folder / ".venv/bin").mkdir(parents=True)
    (folder / ".venv/bin/python").symlink_to(sys.executable)
    (folder / "run_server.py").write_text(
        "import signal, sys, time\n"
        "if sys.argv[1:] == ['wait']:\n"
        "    signal.signal(signal.SIGTERM, lambda *_: sys.exit(7))\n"
        "    print('ready', flush=True)\n"
        "    time.sleep(20)\n"
        "print(sys.argv[1:], sys.stdin.read(), flush=True)\n"
        "sys.exit(3)\n")
    calls, real = [], mac_app._run

    def run(*command):
        calls.append(Path(command[0]).name)
        return real(*command) if command[0] == str(CC) else True

    monkeypatch.setattr(mac_app, "_run", run)
    monkeypatch.setattr(mac_app.sys, "platform", "darwin")
    return folder, calls


@needs_cc
def test_the_app_runs_only_this_server_and_passes_everything_through(home):
    folder, _ = home
    app = mac_app.build(folder)
    program = mac_app.command(folder)[0]
    assert app == folder / "Bambu X2D Connector.app" and Path(program).is_file()
    done = subprocess.run([program, "--check", "a b"], input="hello", capture_output=True, text=True, timeout=20)
    assert (done.stdout, done.returncode) == ("['--check', 'a b'] hello\n", 3)
    info = plistlib.loads((app / "Contents/Info.plist").read_bytes())
    assert info["CFBundleExecutable"] == Path(program).name == info["CFBundleName"]


@needs_cc
def test_stopping_the_app_stops_the_server(home):
    folder, _ = home
    mac_app.build(folder)
    with subprocess.Popen([mac_app.command(folder)[0], "wait"], stdout=subprocess.PIPE, text=True) as p:
        assert p.stdout.readline() == "ready\n"
        p.send_signal(signal.SIGTERM)
        assert p.wait(10) == 7


@needs_cc
def test_an_unchanged_app_keeps_its_signature_and_a_moved_folder_gets_a_new_one(home):
    folder, calls = home
    mac_app.build(folder)
    first = calls.count("cc")
    mac_app.build(folder)
    assert calls.count("cc") == first == 1
    (folder / "Bambu X2D Connector.app/Contents/Resources/made-from.txt").write_text("another folder")
    mac_app.build(folder)
    assert calls.count("cc") == 2 and not list(folder.glob(".app-*"))


def test_no_developer_tools_means_no_compiler_prompt(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(mac_app.sys, "platform", "darwin")
    monkeypatch.setattr(mac_app, "_run", lambda *c: calls.append(c) or False)
    assert mac_app.build(tmp_path) is None
    assert calls == [("/usr/bin/xcode-select", "-p")]


@pytest.mark.parametrize("made", [True, False])
def test_setup_registers_the_app_only_if_it_was_made(tmp_path, monkeypatch, made, capsys):
    before = ["python", "run_server.py"]
    monkeypatch.setattr(setup_cli, "COMMAND", list(before))
    monkeypatch.setattr(setup_cli, "HOME", tmp_path)
    monkeypatch.setattr("builtins.input", lambda *_: "")
    monkeypatch.setattr(mac_app, "build", lambda home: home if made else None)
    setup_cli.offer_named_app()
    assert setup_cli.COMMAND == (mac_app.command(tmp_path) if made else before)
