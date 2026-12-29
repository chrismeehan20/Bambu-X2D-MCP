"""Build only disposable launchers. Do not read or update the user's client registrations."""
import os
import plistlib
import signal
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

import pytest
from PIL import Image

from bambu_mcp import mac_app

CC = Path("/usr/bin/cc")


def _can_compile():
    if sys.platform != "darwin":
        return CC.is_file()
    try:
        return subprocess.run(["/usr/bin/xcode-select", "-p"], capture_output=True).returncode == 0
    except OSError:
        return False


needs_cc = pytest.mark.skipif(not _can_compile(), reason="no C compiler")


def _server(base):
    folder = base / 'My "X2D" é folder'
    (folder / ".venv/bin").mkdir(parents=True)
    (folder / ".venv/bin/python").symlink_to(sys.executable)
    (folder / "run_server.py").write_text(
        "import signal, sys, time\n"
        "assert sys.flags.isolated\n"
        "if sys.argv[1:] == ['wait']:\n"
        "    signal.signal(signal.SIGTERM, lambda *_: sys.exit(7))\n"
        "    print('ready', flush=True)\n"
        "    time.sleep(20)\n"
        "print(sys.argv[1:], sys.stdin.read(), flush=True)\n"
        "sys.exit(3)\n")
    return folder


@pytest.fixture
def home(tmp_path, monkeypatch):
    """Simulate signing tools and compiler output unless a test explicitly invokes the compiler."""
    monkeypatch.setenv("HOME", str(tmp_path / "private"))
    monkeypatch.setattr(mac_app.sys, "platform", "darwin")
    calls = []

    def run(stage, *command):
        calls.append(Path(command[0]).name)
        if command[0] == str(CC):
            binary = Path(command[command.index("-o") + 1])
            binary.write_bytes(b"test")
            binary.chmod(0o700)

    monkeypatch.setattr(mac_app, "_run", run)
    return _server(tmp_path), calls


@pytest.fixture
def program(tmp_path, monkeypatch):
    """Use the real compiler on Mac or Linux, with real ad-hoc signing on macOS."""
    real, darwin = mac_app._run, sys.platform == "darwin"

    def run(stage, *command):
        if darwin or command[0] == str(CC):
            real(stage, *command)

    monkeypatch.setattr(mac_app, "_run", run)
    monkeypatch.setattr(mac_app.sys, "platform", "darwin")
    # A synced checkout's TMPDIR can have Finder metadata. Keep these bundles local.
    with tempfile.TemporaryDirectory(dir="/private/tmp" if darwin else tmp_path) as local:
        monkeypatch.setenv("HOME", local)
        folder = _server(tmp_path)
        app = mac_app.build(folder)
        path = Path(mac_app.command(app)[0])
        assert path.is_file() and path.is_relative_to(Path(local))
        original = path.stat().st_ino
        assert mac_app.build(folder) == app and path.stat().st_ino == original
        yield path


@needs_cc
def test_launcher_passes_stdio_arguments_and_status(program):
    env = dict(os.environ, PYTHONHOME="/nonexistent-python-home")
    done = subprocess.run([program, "--check", "a b"], input="hello", env=env, capture_output=True, text=True, timeout=20)
    assert (done.stdout, done.returncode) == ("['--check', 'a b'] hello\n", 3)
    info = plistlib.loads((program.parents[1] / "Info.plist").read_bytes())
    assert info["CFBundleExecutable"] == program.name == info["CFBundleName"]
    assert info["NSDocumentsFolderUsageDescription"] and "System Events" in info["NSAppleEventsUsageDescription"]
    icon = program.parents[1] / "Resources" / info["CFBundleIconFile"]
    assert icon.name == "X2D.icns" and icon.read_bytes() == mac_app.ICON.read_bytes()
    with Image.open(icon) as image:
        assert image.format == "ICNS" and len(image.info["sizes"]) > 1


@needs_cc
def test_stopping_the_app_stops_the_server(program):
    with subprocess.Popen([program, "wait"], stdout=subprocess.PIPE, text=True) as p:
        assert p.stdout.readline() == "ready\n"
        p.send_signal(signal.SIGTERM)
        assert p.wait(10) == 7


def test_app_stays_local_and_reuses_a_verified_build_without_developer_tools(home):
    folder, calls = home
    collision = folder / f"{mac_app.NAME}.app"
    collision.mkdir()
    marker = collision / "unrelated"
    marker.write_text("keep me")
    app = mac_app.build(folder)
    assert app.is_relative_to(Path.home() / "Library/Application Support") and not app.is_relative_to(folder)
    assert calls == ["xcode-select", "cc", "codesign", "codesign"]
    calls.clear()
    assert mac_app.build(folder) == app
    assert calls == ["codesign"]
    assert marker.read_text() == "keep me"


def test_moved_checkout_builds_side_by_side_and_keeps_previously_registered_app(home):
    folder, calls = home
    old = mac_app.build(folder)
    moved = folder.rename(folder.with_name("moved"))
    new = mac_app.build(moved)
    assert new != old and old.is_dir() and new.is_dir()
    assert calls.count("cc") == 2 and not list(old.parent.parent.glob(".build-*"))


def test_existing_checks_signature_without_creating_an_app_or_folders(home):
    folder, calls = home
    with pytest.raises(mac_app.BuildError, match="No launcher"):
        mac_app.existing(folder)
    assert not (Path.home() / "Library").exists() and calls == []
    app = mac_app.build(folder)
    calls.clear()
    assert mac_app.existing(folder) == app and calls == ["codesign"]


def test_changed_icon_gets_a_separate_signed_build(home, monkeypatch):
    folder, calls = home
    old = mac_app.build(folder)
    original = mac_app.ICON.read_bytes()
    updated = folder / mac_app.ICON.name
    updated.write_bytes(b"new icon")
    monkeypatch.setattr(mac_app, "ICON", updated)
    with pytest.raises(mac_app.BuildError, match="No launcher"):
        mac_app.existing(folder)
    new = mac_app.build(folder)
    assert new != old and calls.count("cc") == 2
    assert (old / "Contents/Resources/X2D.icns").read_bytes() == original
    assert (new / "Contents/Resources/X2D.icns").read_bytes() == updated.read_bytes()


@pytest.mark.parametrize("case", ["changed_stamp", "changed_icon", "linked_icon", "file", "link",
                                  "missing_executable", "bad_signature"])
def test_unrecognized_or_broken_bundle_is_never_overwritten(home, case, monkeypatch):
    folder, calls = home
    app = mac_app.build(folder)
    marker = app.parent / "unrelated"
    marker.write_text("keep")
    if case == "changed_stamp":
        (app / mac_app.STAMP).write_bytes(b"\xff")
    elif case == "changed_icon":
        (app / "Contents/Resources/X2D.icns").write_bytes(b"unexpected")
    elif case == "linked_icon":
        icon = app / "Contents/Resources/X2D.icns"
        icon.unlink()
        icon.symlink_to(mac_app.ICON)
    elif case in ("file", "link"):
        saved = app.rename(app.parent / "saved")
        if case == "file":
            app.write_text("leave alone")
        else:
            app.symlink_to(saved)
    elif case == "missing_executable":
        Path(mac_app.command(app)[0]).unlink()
    else:
        monkeypatch.setattr(mac_app, "_run", lambda *_: (_ for _ in ()).throw(mac_app.BuildError("invalid")))
    calls.clear()
    with pytest.raises(mac_app.BuildError):
        mac_app.existing(folder)
    with pytest.raises(mac_app.BuildError):
        mac_app.build(folder)
    assert "cc" not in calls and marker.read_text() == "keep"
    if case == "file":
        assert app.read_text() == "leave alone"
    if case == "link":
        assert app.is_symlink()


@pytest.mark.parametrize("stage", ["Developer tools check", "Launcher compilation", "Launcher signing",
                                   "Launcher signature verification", "rename"])
def test_build_failure_retains_previous_app_and_allows_retry(home, stage):
    folder, calls = home
    old = mac_app.build(folder)
    folder = folder.rename(folder.with_name("updated"))
    build_step = mac_app._run

    def fail(name, *cmd):
        if name == stage:
            raise mac_app.BuildError(name)
        build_step(name, *cmd)

    with patch.object(mac_app, "_run", fail):
        with pytest.raises(mac_app.BuildError) as failure:
            if stage == "rename":
                with patch.object(Path, "rename", side_effect=OSError("rename failed")):
                    mac_app.build(folder)
            else:
                mac_app.build(folder)
    assert stage in str(failure.value)
    assert ("xcode-select --install" in str(failure.value)) == (stage == "Developer tools check")
    assert Path(mac_app.command(old)[0]).exists() and list(old.parent.parent.iterdir()) == [old.parent]
    assert mac_app.build(folder) != old


def test_missing_source_is_a_recoverable_setup_failure(home, monkeypatch):
    folder, calls = home
    monkeypatch.setattr(mac_app, "SOURCE", folder / "missing")
    with pytest.raises(mac_app.BuildError, match="launcher files"):
        mac_app.build(folder)
    assert calls == []


def test_signing_diagnostic_includes_the_actual_reason(monkeypatch):
    failed = subprocess.CompletedProcess([], 1, b"", b"replacing signature\nFinder information not allowed")
    monkeypatch.setattr(mac_app.subprocess, "run", lambda *a, **k: failed)
    with pytest.raises(mac_app.BuildError, match="Launcher signing failed. Finder information not allowed"):
        mac_app._run("Launcher signing", "/usr/bin/codesign")
