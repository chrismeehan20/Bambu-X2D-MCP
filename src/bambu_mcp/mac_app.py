"""Build a named, ad-hoc signed launcher for the Claude Desktop registration."""
from __future__ import annotations

import hashlib
import json
import os
import plistlib
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

NAME = "Bambu X2D Connector"
BUNDLE_ID = "com.github.chrismeehan20.bambu-x2d-mcp"
SOURCE = Path(__file__).with_name("launcher.c")
ICON = Path(__file__).with_name("X2D.icns")
STAMP = Path("Contents/Resources/made-from.txt")


class BuildError(RuntimeError):
    """The launcher could not be prepared. Keep any existing registration."""


def _run(stage: str, *command: str) -> None:
    try:
        done = subprocess.run(command, capture_output=True, timeout=120)
    except subprocess.TimeoutExpired as exc:
        raise BuildError(f"{stage} timed out.") from exc
    except OSError as exc:
        raise BuildError(f"{stage} failed ({exc.strerror}).") from exc
    if done.returncode:
        lines = done.stderr.decode(errors="replace").strip().splitlines()
        reason = lines[-1][:400] if lines else f"exit code {done.returncode}"
        raise BuildError(f"{stage} failed. {reason}")


def _info() -> bytes:
    return plistlib.dumps({
        "CFBundleIdentifier": BUNDLE_ID, "CFBundleName": NAME, "CFBundleDisplayName": NAME, "CFBundleExecutable": NAME,
        "CFBundlePackageType": "APPL", "CFBundleVersion": "1", "CFBundleShortVersionString": "1", "LSUIElement": True,
        "CFBundleIconFile": ICON.name,
        "NSDocumentsFolderUsageDescription": "Runs the connector and opens your print projects stored in Documents.",
        "NSLocalNetworkUsageDescription": "Reads your X2D's status and camera on this network.",
        "NSAppleEventsUsageDescription": "Uses System Events to check Bambu Studio windows and open projects you request."})


def command(app: Path) -> list[str]:
    return [str(app / "Contents/MacOS" / NAME)]


def _private(path: Path, *, create: bool = False) -> None:
    if create:
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
    attrs = path.lstat()
    if not stat.S_ISDIR(attrs.st_mode) or attrs.st_uid != os.getuid() or attrs.st_mode & 0o022:
        raise BuildError(f"Expected a local directory writable only by you at {path}.")


def _verify(app: Path, info: bytes, stamp: bytes, icon: bytes) -> None:
    executable = Path(command(app)[0])
    manifest = app / "Contents/Info.plist"
    mark = app / STAMP
    artwork = mark.parent / ICON.name
    paths = (app, app / "Contents", executable.parent, mark.parent, executable, manifest, mark, artwork)
    if (any(path.is_symlink() for path in paths) or not executable.is_file() or not os.access(executable, os.X_OK)
            or not manifest.is_file() or not mark.is_file() or not artwork.is_file()
            or manifest.read_bytes() != info or mark.read_bytes() != stamp or artwork.read_bytes() != icon):
        raise BuildError(f"Unrecognized or incomplete launcher at {app}. No existing files were replaced.")
    _run("Launcher signature verification", "/usr/bin/codesign", "--verify", "--strict", str(app))


def build(home: Path) -> Path:
    """Reuse a verified build or publish a new one beside it. Never replace a registered bundle."""
    return _launcher(home, create=True)


def existing(home: Path) -> Path:
    """Verify the launcher for this installation without writing files or running a compiler."""
    return _launcher(home, create=False)


def _launcher(home: Path, *, create: bool) -> Path:
    if sys.platform != "darwin":
        raise BuildError("The named launcher requires macOS.")
    try:
        return _build(home.resolve(), create=create)
    except OSError as exc:
        raise BuildError(f"Could not read or write the launcher files ({exc}).") from exc


def _build(home: Path, *, create: bool) -> Path:
    source, info, icon = SOURCE.read_bytes(), _info(), ICON.read_bytes()
    paths = {"PYTHON": str(home / ".venv/bin/python"), "SCRIPT": str(home / "run_server.py")}
    if not os.access(paths["PYTHON"], os.X_OK) or not Path(paths["SCRIPT"]).is_file():
        raise BuildError("The connector's Python or run_server.py is missing. Run setup.sh from the connector folder.")
    key = hashlib.sha256(source + info + json.dumps(paths).encode() + icon).hexdigest()
    # A synced checkout can acquire Finder metadata that invalidates strict signature verification.
    root = Path.home() / "Library/Application Support/Bambu X2D MCP/Launchers"
    slot = root / key
    app = slot / f"{NAME}.app"
    if not create and not slot.exists():
        raise BuildError("No launcher for this installation. Run setup.sh and choose the Claude Desktop launcher.")
    _private(root.parent, create=create)
    _private(root, create=create)
    if slot.is_symlink():
        raise BuildError(f"Cannot use a launcher directory that is a symbolic link at {slot}.")
    if not create or slot.exists():
        _private(slot)
        _verify(app, info, key.encode(), icon)
        return app

    # Only compilation needs the developer tools. Invoking cc without them can start an installer.
    try:
        _run("Developer tools check", "/usr/bin/xcode-select", "-p")
    except BuildError as exc:
        raise BuildError(f"{exc} Check Apple's command line tools with xcode-select --install.") from exc

    with tempfile.TemporaryDirectory(dir=root, prefix=".build-") as tmp:
        new = Path(tmp) / app.name
        (new / "Contents/MacOS").mkdir(parents=True)
        (new / STAMP).parent.mkdir()
        (new / "Contents/Info.plist").write_bytes(info)
        (new / STAMP).write_bytes(key.encode())
        (new / STAMP.parent / ICON.name).write_bytes(icon)
        # Compile the exact bytes used for the key. Keep UTF-8 paths intact in the C string literals.
        src = Path(tmp) / "launcher.c"
        src.write_bytes(source)
        defines = [f"-D{k}={json.dumps(v, ensure_ascii=False)}" for k, v in paths.items()]
        _run("Launcher compilation", "/usr/bin/cc", "-O2", "-Wall", *defines, "-o", command(new)[0], str(src))
        _run("Launcher signing", "/usr/bin/codesign", "--force", "--sign", "-", "--identifier", BUNDLE_ID, str(new))
        _verify(new, info, key.encode(), icon)
        # Reserve an empty directory exclusively. Even a simultaneous setup cannot overwrite an existing app.
        slot.mkdir(mode=0o700)
        try:
            new.rename(app)
        except OSError:
            slot.rmdir()  # Only our empty directory. Never recursively remove any installed files.
            raise
    return app
