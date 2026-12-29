"""The questions setup.sh asks, in one go: pair the printer, check everything, add the connector to your apps.

Everything here needs a person at a terminal. Without one it only runs the checks.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import tomllib
from collections.abc import Callable
from pathlib import Path

from . import connection, mac_app

NAME = "bambu-x2d"
HOME = Path(__file__).resolve().parents[2]
COMMAND = [str(HOME / ".venv/bin/python"), str(HOME / "run_server.py")]
CLAUDE_CONFIG = Path.home() / "Library/Application Support/Claude/claude_desktop_config.json"
CODEX_CONFIG = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex") / "config.toml"
CODEX_WAIT = 900
EXIT = {"ok": 0, "warn": 2, "fail": 1}


def report(res: dict) -> int:
    for c in res["checks"]:
        print(f"{c['status'].upper():8} {c['check']}: {c['detail']}")
        if c.get("what_to_do"):
            print(f"{'':9}-> {c['what_to_do']}")
    return EXIT[res["overall"]]


def _ask(question: str, default: bool) -> bool:
    try:
        answer = input(f"{question} [{'Y/n' if default else 'y/N'}] ").strip().lower()
    except (EOFError, KeyboardInterrupt):
        print()
        return False
    return answer in ("y", "yes") if answer else default


def _write_json(path: Path, data: dict) -> None:
    _write(path, json.dumps(data, indent=2) + "\n")


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile("w", dir=path.parent, delete=False, encoding="utf-8") as f:
        temp = Path(f.name)
        try:
            f.write(text)
            f.flush()
            os.replace(temp, path)
        finally:
            temp.unlink(missing_ok=True)


def _backup(path: Path) -> Path:
    """Keep the old settings private, even on retries within the same second."""
    prefix = f"{path.stem}.backup-{time.strftime('%Y%m%d-%H%M%S')}-"
    with path.open("rb") as src, tempfile.NamedTemporaryFile(
            dir=path.parent, prefix=prefix, suffix=path.suffix, delete=False) as backup:
        shutil.copyfileobj(src, backup)
        return Path(backup.name)


def offer_features(config: Path) -> None:
    """A config.json from an older version has these switched off."""
    cfg = connection._config(config)
    off = [k for k in connection.FEATURES if k in cfg and not connection.enabled(cfg, k)]
    if off and _ask(f"Turned off in config.json: {', '.join(connection.FEATURES[k] for k in off)}. Turn on?", True):
        with connection._locked(config):
            current = connection._config(config)
            connection._write(config, {**current, **dict.fromkeys(off, True)})


def _claude_settings(path: Path) -> dict | None:
    """The Claude app's settings, or None if they can't be read safely."""
    if path.is_symlink() or path.exists() and not path.is_file():
        return None
    try:
        text = path.read_text() if path.exists() else ""
        data = json.loads(text) if text.strip() else {}
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) and isinstance(data.get("mcpServers", {}), dict) else None


def add_to_claude_app(path: Path) -> bool:
    """False only if it was wanted and didn't work."""
    entry = {"command": COMMAND[0], "args": COMMAND[1:]}
    data = _claude_settings(path)
    existing = (data or {}).get("mcpServers", {}).get(NAME)
    if isinstance(existing, dict) and all(existing.get(k) == v for k, v in entry.items()):
        print("Claude app: already added.")
        return True
    if data is not None:
        if not _ask("Replace the Claude app's existing bambu-x2d command?" if existing is not None
                    else "Add it to the Claude app?", existing is None):
            return True
        data = _claude_settings(path)  # read again: the app may have changed it while the question was open
    if data is None:
        print(f"{path} isn't valid, so it was left alone. README.md shows how to add the connector by hand.")
        return False
    if data.get("mcpServers", {}).get(NAME) != existing:
        print("Claude's connector changed while the question was open. No settings were changed.")
        return False
    if path.exists():
        backup = _backup(path)
        print("Backup of the old settings:", backup.name)
    settings = existing if isinstance(existing, dict) and "command" in existing else {}
    data.setdefault("mcpServers", {})[NAME] = {**settings, **entry}
    _write_json(path, data)
    print("Added. Quit Claude completely (Cmd+Q) and open it again.")
    return True


def add_to_cli(tool: str, label: str, options: list[str]) -> bool:
    """Claude Code and Codex keep their own lists of servers, and each has a command to change it. False only if it was
    wanted and didn't work. An entry that works is never removed before its replacement has been accepted."""
    found = shutil.which(tool)
    if not found:
        return True

    def call(*args: str) -> subprocess.CompletedProcess:
        return subprocess.run([found, "mcp", *args], capture_output=True, text=True, timeout=60)

    def add(name: str) -> str:
        """Why it was refused, or nothing."""
        done = call("add", *options, name, "--", *COMMAND)
        if done.returncode == 0:
            return ""
        if "already exists" in f"{done.stderr} {done.stdout}".lower():
            return "already exists"
        return f"exit code {done.returncode}"

    def remove(name: str) -> bool:
        scope = ["--scope", "user"] if tool == "claude" else []
        return call("remove", name, *scope).returncode == 0

    old = call("get", NAME)
    replace = old.returncode == 0
    if replace and all(part in (old.stdout or "") for part in COMMAND):
        print(f"{label}: already added.")
        return True
    if not _ask(f"{label} already has {NAME}. Point it at this copy?" if replace else f"Add it to {label}?", False):
        return True
    by_hand = "README.md shows the command to run by hand."
    spare = f"{NAME}-new"
    if replace:
        stored = call("get", spare)
        if stored.returncode == 0:
            if not stored.stdout.strip() or not _ask(f"{label} also has {spare}. Replace this temporary entry too?", False):
                print(f"{label}: left both entries unchanged. {by_hand}")
                return False
            if not remove(spare):
                print(f"{label}: couldn't replace {spare}. The old connector was left alone.")
                return False
        refused = add(spare)
        if refused:
            print(f"{label} refused: {refused}. The old entry is still there and unchanged. {by_hand}")
            return False
        current = call("get", NAME)
        if current.returncode != 0 or current.stdout != old.stdout or not remove(NAME):
            print(f"{label}: couldn't safely replace {NAME}. {by_hand}")
            if not remove(spare):
                print(f"The temporary server {spare} may also still be registered.")
            return False
    refused = add(NAME)
    if refused and replace:
        print(f"{label} refused to use the old name: {refused}. The connector is there as {spare} instead, and works the same.")
        return False
    if refused:
        print(f"{label} refused: {refused}. {by_hand}")
        return False
    if replace and not remove(spare):
        print(f"Added to {label}, but couldn't remove temporary server {spare}. Check the server list.")
        return False
    print(f"Added to {label}.")
    return True


def let_codex_wait(path: Path, *, require_current: bool = False) -> None:
    """Codex gives a tool 60 seconds unless its config.toml says otherwise. Slicing can take longer."""
    if path.is_symlink() or not path.is_file():
        return
    try:
        text = path.read_text()
        before = tomllib.loads(text)
        entry = before["mcp_servers"][NAME]
    except (OSError, ValueError, KeyError, TypeError):
        return
    if not isinstance(entry, dict) or (require_current and (
            entry.get("command") != COMMAND[0] or (entry.get("args") or []) != COMMAND[1:])):
        return
    line, header = f"tool_timeout_sec = {CODEX_WAIT}", f"[mcp_servers.{NAME}]"
    if "tool_timeout_sec" in entry or not _ask("Codex stops waiting after 60 seconds, and slicing can take longer. Let it wait "
                                               f"{CODEX_WAIT // 60} minutes for this connector?", True):
        return
    try:
        if path.is_symlink() or not path.is_file():
            return
        text = path.read_text()  # read again: the question took time
        expected = tomllib.loads(text)
        if expected["mcp_servers"][NAME] != entry:
            print("The Codex connector changed while the question was open. No settings were changed.")
            return
        new = re.sub(rf"^{re.escape(header)}[ \t]*$", f"{header}\n{line}", text, count=1, flags=re.M)
        after = tomllib.loads(new)
        expected["mcp_servers"][NAME]["tool_timeout_sec"] = CODEX_WAIT
    except (OSError, ValueError, KeyError, TypeError):
        after, expected = 0, 1
    if after != expected:
        print(f"That didn't work, and nothing was changed. In {path}, under {header}, add:  {line}")
        return
    backup = _backup(path)
    _write(path, new)
    print("Done. Backup of the old settings:", backup.name)


def offer_named_app() -> None:
    """Start the server through an app with its own name, if this Mac can make one. Otherwise keep starting Python."""
    target = mac_app.command(HOME)
    if not Path(target[0]).exists() and not _ask(
            f"\nList this connector as \"{mac_app.NAME}\" in macOS privacy settings, instead of as Python? macOS asks for its "
            "permissions again under that name.", True):
        return
    if mac_app.build(HOME) is None:
        print("Couldn't make the named app, so macOS will list this connector as Python. For the app, install Apple's command line "
              "tools with  xcode-select --install  and run setup.sh again.")
        return
    COMMAND[:] = target
    print(f"Made {mac_app.NAME}.app in this folder.")


def run(config: Path, health: Callable[[bool], dict]) -> int:
    person = connection.at_terminal()
    print("X2D connector", connection.version())
    if person:
        offer_features(config)
        cfg = connection._config(config)
        paired = bool(connection.control_binding(cfg))
        if not paired and _ask("\nConnect to your X2D now? It should be on, and on the same network as this Mac.", True):
            try:
                connection.pair(config)
            except (ValueError, RuntimeError, OSError) as e:
                print(f"Not paired: {e}\nYou can still prepare and slice projects offline.")
        cfg = connection._config(config)
        if connection.control_binding(cfg) and "allow_control" not in cfg:  # asked once
            print()
            connection.set_control(config, True, remember_no=True)
    print("\nChecking everything...")
    # Pairing has already tested the camera if authorized. A separate check needs --check --camera.
    code = report(health(False))
    if person:
        if sys.platform == "darwin":
            offer_named_app()
        print()
        failed = [] if add_to_claude_app(CLAUDE_CONFIG) is not False else ["the Claude app"]
        for tool, label, options in (("claude", "Claude Code", ["--transport", "stdio", "--scope", "user"]),
                                     ("codex", "Codex", [])):
            try:
                if not add_to_cli(tool, label, options):
                    failed.append(label)
                elif tool == "codex":
                    let_codex_wait(CODEX_CONFIG, require_current=True)
            except (OSError, subprocess.SubprocessError) as e:
                print(f"{label}: didn't answer ({type(e).__name__}). Check it with:  {tool} mcp list")
                failed.append(label)
        print(f"\nInstalled in {HOME}. Keep the folder there. Run setup.sh again any time.")
        if failed:
            print(f"FAIL     Could not finish setting up {' and '.join(failed)}. See above.")
            return EXIT["fail"]
    return code
