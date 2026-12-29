"""A small app around the server, so that macOS lists this connector by name in Privacy & Security.

Claude's desktop app makes every connector responsible for its own permissions. Without this app the entry reads
"python3.12", and turning it on also covers any other script that macOS holds that same Python responsible for.
"""
from __future__ import annotations

import hashlib
import json
import os
import plistlib
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

NAME = "Bambu X2D Connector"
BUNDLE_ID = "com.github.chrismeehan20.bambu-x2d-mcp"
SOURCE = Path(__file__).with_name("launcher.c")


def _run(*command: str) -> bool:
    try:
        return subprocess.run(command, capture_output=True, timeout=120).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _info() -> bytes:
    return plistlib.dumps({
        "CFBundleIdentifier": BUNDLE_ID, "CFBundleName": NAME, "CFBundleDisplayName": NAME, "CFBundleExecutable": NAME,
        "CFBundlePackageType": "APPL", "CFBundleVersion": "1", "CFBundleShortVersionString": "1", "LSUIElement": True,
        "NSLocalNetworkUsageDescription": "Reads your X2D's status and camera on this network.",
        "NSAppleEventsUsageDescription": "Opens the projects you ask for in Bambu Studio."})


def command(home: Path) -> list[str]:
    return [str(home / f"{NAME}.app/Contents/MacOS/{NAME}")]


def build(home: Path) -> Path | None:
    """Make the app in this folder, or keep the one that's there. None if this Mac can't make it.

    An unchanged app is left alone: signing it again would look like a different program to macOS and lose its permissions.
    """
    if sys.platform != "darwin" or not _run("/usr/bin/xcode-select", "-p"):
        return None  # without Apple's command line tools, calling cc would open an installer
    app, info = home / f"{NAME}.app", _info()
    paths = {"PYTHON": str(home / ".venv/bin/python"), "SCRIPT": str(home / "run_server.py")}
    made_from = hashlib.sha256(SOURCE.read_bytes() + info + json.dumps(paths).encode()).hexdigest()
    stamp = Path("Contents/Resources/made-from.txt")
    if app.is_symlink():
        return None
    try:
        if (app / stamp).read_text() == made_from and _run("/usr/bin/codesign", "--verify", "--strict", str(app)):
            return app
    except OSError:
        pass
    with tempfile.TemporaryDirectory(dir=home, prefix=".app-") as tmp:
        new = Path(tmp) / app.name
        (new / "Contents/MacOS").mkdir(parents=True)
        (new / stamp).parent.mkdir()
        (new / "Contents/Info.plist").write_bytes(info)
        (new / stamp).write_text(made_from)
        # json's \uXXXX escapes aren't valid for every character in C, so keep the path's own bytes.
        defines = [f"-D{k}={json.dumps(v, ensure_ascii=False)}" for k, v in paths.items()]
        if not (_run("/usr/bin/cc", "-O2", "-Wall", *defines, "-o", str(new / "Contents/MacOS" / NAME), str(SOURCE))
                and _run("/usr/bin/codesign", "--force", "--sign", "-", "--identifier", BUNDLE_ID, str(new))):
            return None
        if app.exists():
            shutil.rmtree(app)
        os.replace(new, app)
    return app
