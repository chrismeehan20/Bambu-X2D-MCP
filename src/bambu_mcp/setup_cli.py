"""The questions setup.sh asks, in one go: pair the printer, check everything, add the connector to your apps.

Everything here needs a person at a terminal. Without one it only runs the checks.
"""
from __future__ import annotations

import hashlib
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
CLAUDE_CODE_CONFIG = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home()) / ".claude.json"
CODEX_CONFIG = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex") / "config.toml"
CODEX_WAIT = 900
EXIT = {"ok": 0, "warn": 2, "fail": 1}


def report_permissions(check: dict) -> None:
    """Report the current client's permissions independently of printer connectivity."""
    states = {True: "allowed", False: "missing", None: "unknown"}
    owner = check["owner"] or "unverified program"
    print(f"Studio permissions for {owner} — Accessibility {states[check['accessibility']]}, "
          f"Screen & System Audio Recording {states[check['screen_recording']]}.")


def request_permission(owner: str | None, permission: str) -> None:
    """Request only the specified privilege for the verified launcher, never for a terminal."""
    from . import mac_permissions
    from .mac_desk import MacDesk

    if permission not in ("screen_recording", "accessibility"):
        raise ValueError("Unsupported permission.")
    if (owner != mac_app.NAME or
            mac_permissions.permission_holder() != mac_app.command(mac_app.existing(connection.HOME))[0]):
        flag = "--request-" + permission.replace("_", "-")
        raise ValueError(f"Run {flag} through the installed {mac_app.NAME}.app.")
    desk = MacDesk()
    try:
        if permission == "screen_recording":
            desk.quartz.CGRequestScreenCaptureAccess()
        else:
            desk.ax.AXIsProcessTrustedWithOptions({desk.ax.kAXTrustedCheckOptionPrompt: True})
    except Exception as exc:
        raise RuntimeError("Could not request access from macOS. Check System Settings.") from exc


def report(res: dict) -> int:
    permissions = res.get("studio_permissions")
    if permissions and permissions["status"] != "skipped":
        report_permissions(permissions)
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


def _matches(entry: object, command: list[str]) -> bool:
    return isinstance(entry, dict) and entry.get("command") == command[0] and entry.get("args", []) == command[1:]


def _upgrade_identity() -> tuple[dict | None, bytes | None]:
    """Verify the registered app without compiling or launching it. Allow Python and CLI-only installations."""
    data = _claude_settings(CLAUDE_CONFIG)
    if data is None:
        raise mac_app.BuildError("Could not verify the Claude Desktop settings.")
    servers = data.get("mcpServers", {})
    if NAME not in servers:
        return None, None
    entry = servers[NAME]
    if _matches(entry, COMMAND):
        return entry, None
    # existing() verifies the bundle signature, icon, stamp, executable and checkout paths.
    command = mac_app.command(mac_app.existing(HOME))
    if not _matches(entry, command):
        raise mac_app.BuildError("Claude Desktop points to a different launcher or installation.")
    with Path(command[0]).open("rb") as executable:
        return entry, hashlib.file_digest(executable, "sha256").digest()


def upgrade() -> int:
    """Sync dependencies in place without pairing, replacing a launcher or changing client settings."""
    try:
        before = _upgrade_identity()
        print("Updating the connector in place...", flush=True)
        subprocess.run(["uv", "sync", "--frozen", "--no-dev", "--quiet"], cwd=HOME, check=True,
                       stdin=subprocess.DEVNULL, env={**os.environ, "UV_PROJECT_ENVIRONMENT": str(HOME / ".venv")})
        if _upgrade_identity() != before:
            raise mac_app.BuildError("The launcher or Claude Desktop registration changed during the upgrade.")
    except (OSError, subprocess.SubprocessError, mac_app.BuildError) as exc:
        print(f"Upgrade stopped. {exc}", file=sys.stderr)
        print("Check the installation directory and registration. Run bash setup.sh for interactive setup. "
              "A different launcher may require new macOS permissions.", file=sys.stderr)
        return EXIT["fail"]
    if before[1] is not None:
        print("Verified the same signed Claude Desktop launcher before and after the upgrade.")
    print(f"X2D connector {connection.version()} updated. Restart your clients and run health_check in each.")
    return EXIT["ok"]


def add_to_claude_app(path: Path, offer_launcher: bool = False) -> bool:
    """Only Claude Desktop uses the named launcher. Keep each client's command independent."""
    data = _claude_settings(path)
    if data is None:
        print(f"{path} isn't valid, so it was left alone. README.md shows how to add the connector by hand.")
        return False
    existing = data.get("mcpServers", {}).get(NAME)
    if existing is None and not _ask("Add it to Claude Desktop?", True):
        print("Skipped Claude Desktop.")
        return True
    if existing is not None and (not isinstance(existing, dict) or "command" not in existing):
        print("Unrecognized Claude Desktop entry. It was left unchanged.")
        return False
    if offer_launcher and existing is not None and existing.get("command") != COMMAND[0]:
        try:
            if _matches(existing, mac_app.command(mac_app.existing(HOME))):
                print(f"Claude Desktop already added. Keeping the verified {mac_app.NAME} launcher.")
                return True
        except mac_app.BuildError:
            pass  # Only interactive setup can offer another launcher, with separate replacement approval.
    command, label = COMMAND, "Python"
    if offer_launcher and _ask(f'Use "{mac_app.NAME}" for Claude Desktop so macOS can list it by name? '
                               "Switching launchers requires new permissions.", True):
        try:
            command, label = mac_app.command(mac_app.build(HOME)), mac_app.NAME
            print("Verified launcher executable:", command[0])
        except mac_app.BuildError as exc:
            print(f"Could not prepare the Claude Desktop launcher. {exc}")
            if existing is not None:
                print("The existing Claude Desktop registration was left unchanged.")
                return False
            if not _ask("Register Python with Claude Desktop instead?", True):
                print("Skipped Claude Desktop.")
                return False
    if _matches(existing, command):
        print(f"Claude Desktop already added using {label}.")
        return True
    if existing is not None and not _ask(f"Replace Claude Desktop's existing {NAME} command with {label}?", False):
        print("Skipped replacement. Claude Desktop will keep its existing command.")
        return True
    data = _claude_settings(path)  # re-read after all questions and the build
    if data is None or data.get("mcpServers", {}).get(NAME) != existing:
        print("Claude's connector changed while the question was open. No settings were changed.")
        return False
    if path.exists():
        backup = _backup(path)
        print("Backup of the old settings:", backup.name)
    data.setdefault("mcpServers", {})[NAME] = {**(existing or {}), "command": command[0], "args": command[1:]}
    _write_json(path, data)
    print(f"Registered {label} with Claude Desktop. Quit Claude completely (Cmd+Q) and open it again.")
    return True


def _cli_entry(tool: str, name: str) -> dict | None:
    """CLI output can omit tools and settings. None means absent. An empty dict blocks unknown entries."""
    path = CODEX_CONFIG if tool == "codex" else CLAUDE_CODE_CONFIG
    if path.is_symlink() or path.exists() and not path.is_file():
        return {}
    try:
        text = path.read_text()
        entry = (tomllib.loads(text)["mcp_servers"] if tool == "codex" else json.loads(text)["mcpServers"])[name]
    except (FileNotFoundError, KeyError):
        return None
    except (OSError, ValueError, TypeError):
        return {}
    return entry if isinstance(entry, dict) else {}


def _plain_stdio(entry: dict | None) -> bool:
    """Only a plain command can be recreated by a bare 'mcp add'."""
    if not entry or not isinstance(entry.get("command"), str) or entry.get("type", "stdio") != "stdio":
        return False
    args = entry.get("args", [])
    return (entry.get("env", {}) == {} and not entry.keys() - {"type", "command", "args", "env"}
            and (args == [] or isinstance(args, list) and len(args) == 1 and isinstance(args[0], str)
                 and Path(args[0]).name == "run_server.py"))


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
        if _cli_entry(tool, name) is not None:
            return "registration changed during setup"
        done = call("add", *options, name, "--", *COMMAND)
        if done.returncode == 0:
            return ""
        if "already exists" in f"{done.stderr} {done.stdout}".lower():
            return "already exists"
        return f"exit code {done.returncode}"

    def remove(name: str, expected: dict | None) -> bool:
        if not _plain_stdio(expected) or _cli_entry(tool, name) != expected:
            return False
        scope = ["--scope", "user"] if tool == "claude" else []
        return call("remove", name, *scope).returncode == 0

    old = call("get", NAME)
    entry = _cli_entry(tool, NAME)
    replace = old.returncode == 0 or entry is not None
    if _matches(entry, COMMAND):
        print(f"{label}: already added.")
        return True
    if not _ask(f"{label} already has {NAME}. Point it at this copy?" if replace else f"Add it to {label}?", False):
        return True
    by_hand = "README.md shows the command to run by hand."
    spare = f"{NAME}-new"
    if replace:
        if old.returncode or not _plain_stdio(entry):
            print(f"{label} has custom settings or its registration couldn't be verified. No changes made. "
                  f"In your {NAME} entry, keep the other fields and set command to {COMMAND[0]} "
                  f"and args to {json.dumps(COMMAND[1:])}.")
            return False
        stored = call("get", spare)
        prior_spare = _cli_entry(tool, spare)
        if stored.returncode == 0 or prior_spare is not None:
            if stored.returncode or not _plain_stdio(prior_spare):
                print(f"{label}: couldn't safely replace {spare}. Both registrations were left alone.")
                return False
            if not stored.stdout.strip() or not _ask(f"{label} also has {spare}. Replace this temporary entry too?", False):
                print(f"{label}: left both entries unchanged. {by_hand}")
                return False
            if not remove(spare, prior_spare):
                print(f"{label}: couldn't replace {spare}. The old connector was left alone.")
                return False
        refused = add(spare)
        if refused:
            print(f"{label} refused: {refused}. The old entry is still there and unchanged. {by_hand}")
            return False
        replacement = _cli_entry(tool, spare)
        if not _matches(replacement, COMMAND) or not _plain_stdio(replacement):
            print(f"{label}: couldn't verify {spare}. The original entry was left alone. Check the server list.")
            return False
        current = call("get", NAME)
        if current.returncode != 0 or current.stdout != old.stdout or not remove(NAME, entry):
            print(f"{label}: couldn't safely replace {NAME}. {by_hand}")
            if not remove(spare, replacement):
                print(f"The temporary server {spare} may also still be registered.")
            return False
    refused = add(NAME)
    if refused and replace:
        print(f"{label} refused to use the old name: {refused}. The connector is there as {spare} instead, and works the same.")
        return False
    if refused:
        print(f"{label} refused: {refused}. {by_hand}")
        return False
    if replace and not remove(spare, replacement):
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
    if not isinstance(entry, dict) or (require_current and not _matches(entry, COMMAND)):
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
    print("\nChecking this terminal session. Permissions can differ inside each client.")
    # Pairing has already tested the camera if authorized. A separate check needs --check --camera.
    code = report(health(False))
    if person:
        print()
        failed = [] if add_to_claude_app(CLAUDE_CONFIG, sys.platform == "darwin") is not False else ["Claude Desktop"]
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
        print("Restart each registered client and run health_check from its chat to verify its own permissions.")
        if failed:
            print(f"FAIL     Could not finish setting up {' and '.join(failed)}. See above.")
            return EXIT["fail"]
    return code
