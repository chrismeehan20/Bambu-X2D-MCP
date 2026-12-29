"""One detached read-only X2D monitor per shared connector home.

The process holds a kernel lock for its whole lifetime. The lock is handed to
the worker at launch so simultaneous stdio clients cannot both start one.
"""
from __future__ import annotations

import fcntl
import hashlib
import http.client
import json
import os
import re
import secrets
import stat
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

# Launch this exact checkout under isolated Python, like run_server.py.
if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from bambu_mcp import connection, printer

_ACTIVE = {"RUNNING", "PAUSE", "PREPARE", "SLICING"}
_STATES = _ACTIVE | {"IDLE", "FINISH", "FAILED"}
_HISTORY = 100
_MESSAGES = {
    "started": "A print is active.",
    "paused": "Print paused. Check printer_status for details.",
    "resumed": "Printing resumed.",
    "fault": "The printer reports a fault. Check printer_status.",
    "stalled": "No layer or percentage change. Check the print, as long layers can also cause this.",
    "progressing": "Print progress changed again.",
    "offline": "No verified status from the printer.",
    "reconnected": "Printer status is available again.",
    "finished": "The printer reported completion.",
    "failed": "The printer reported a failure or a stopped print.",
    "idle": "The printer became idle without reporting an outcome.",
    "changed": "A different job is active. The previous outcome is unknown.",
    "unconfirmed": "The reported result belongs to a different job. Check the previous outcome.",
    "unknown": "The printer reported an unfamiliar state.",
}


def _timestamp():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class _Tracker:
    """Compare consecutive polls in memory. Never persist raw printer text or job names."""

    def __init__(self, stall_minutes):
        self.stall_seconds = 60 * stall_minutes
        self.state = self.job = self.progress = None
        self.changed_at = 0
        self.faults = set()
        self.offline = self.stalled = self.unknown = False

    def sample(self, status, now):
        kinds = []
        if status is None:
            if not self.offline:
                kinds.append("offline")
            self.offline = True
            return kinds, {"state": "OFFLINE"}

        if self.offline:
            kinds.append("reconnected")
        state = status.get("state")
        state = state if isinstance(state, str) and state in _STATES else "UNKNOWN"
        job = status.get("job")
        different = bool(self.job and job and self.job != job)
        new_job = different and self.state in _ACTIVE and state in _ACTIVE
        if new_job:
            kinds.append("changed")
        if state == "PAUSE" and (new_job or self.state != "PAUSE"):
            kinds.append("paused")
        elif not new_job and state == "RUNNING" and self.state == "PAUSE":
            kinds.append("resumed")
        elif state in _ACTIVE and self.state not in _ACTIVE:
            kinds.append("started")
        elif self.state in _ACTIVE and different and state in {"FINISH", "FAILED"}:
            kinds.append("unconfirmed")
        elif self.state in _ACTIVE and state in {"FINISH", "FAILED", "IDLE"}:
            kinds.append({"FINISH": "finished", "FAILED": "failed", "IDLE": "idle"}[state])
        elif state == "UNKNOWN" and not self.unknown:
            kinds.append("unknown")

        errors = status.get("errors") or {}
        faults = {str(e.get("code")) for e in errors.get("hms") or []
                  if isinstance(e, dict) and e.get("level") not in {"info", "common"}}
        if errors.get("print_error"):
            faults.add(str(errors["print_error"].get("code")))
        if faults - self.faults:
            kinds.append("fault")
        self.faults = faults

        percent = status.get("progress_percent")
        if type(percent) not in (int, float) or not 0 <= percent <= 100:
            percent = None
        layer = status.get("layer")
        if not isinstance(layer, str) or not re.fullmatch("[0-9]{1,7}/[0-9]{1,7}", layer):
            layer = None
        progress = percent, layer
        if (state != "RUNNING" or self.state != state or self.offline or self.unknown or new_job
                or progress == (None, None) or progress != self.progress):
            if self.stalled and not (new_job or self.offline) and state == "RUNNING" and progress != (None, None):
                kinds.append("progressing")
            self.changed_at, self.stalled = now, False
        elif not self.stalled and now - self.changed_at >= self.stall_seconds:
            kinds.append("stalled")
            self.stalled = True
        self.unknown, self.offline = state == "UNKNOWN", False
        # A partial report is not proof that the previously observed job ended.
        if not self.unknown:
            self.state, self.job, self.progress = state, job, progress
        return kinds, {"state": state, "progress_percent": percent, "layer": layer}


def _settings(config):
    cfg = connection._config(config)
    identity = connection.control_binding(cfg)
    if not identity:
        raise connection.ConfigurationError("Pair the X2D before starting a watch. " + connection.how_to_pair())
    if cfg.get("allow_watch", True) is not True:
        raise connection.ConfigurationError("Background monitoring is disabled in config.json.")
    url = cfg.get("watch_webhook", "")
    if url != "":
        try:
            if (not isinstance(url, str) or len(url) > 4096 or not url.isascii()
                    or not url.isprintable() or any(c in url for c in " \\#")):
                raise ValueError
            parts = urlsplit(url)
            if (parts.scheme != "https" or not parts.hostname or parts.username is not None
                    or parts.port == 0 or parts.path.startswith("//")):
                raise ValueError
        except ValueError:
            raise connection.ConfigurationError(
                "Set watch_webhook locally to a valid HTTPS URL without credentials or a fragment, or remove it."
            ) from None
    return hashlib.sha256((identity + url).encode()).hexdigest(), url


def _notify(url, events):
    """One verified HTTPS request per transition batch. No redirects, response bodies, logs or retries."""
    try:
        parts = urlsplit(url)
        path = (parts.path or "/") + ("?" + parts.query if parts.query else "")
        body = {"text": "X2D • " + " ".join(event["message"] for event in events), "events": events}
        client = http.client.HTTPSConnection(parts.hostname, parts.port, timeout=5)
        try:
            client.request("POST", path, json.dumps(body).encode(), {"Content-Type": "application/json"})
            with client.getresponse() as response:
                return 200 <= response.status < 300
        finally:
            client.close()
    except Exception:  # Never expose an endpoint or its secrets in the event log.
        return False


def _owns(path, state):
    # If the cache was removed or replaced, an orphaned worker must not overwrite a newer watch.
    return connection._config(path).get("watch_id") == state["watch_id"]


def _check(config, path, state):
    if path.with_name("stop").exists() or not _owns(path, state):
        return False
    if _settings(config)[0] != state["binding"]:
        raise connection.ConfigurationError("Pairing or notification settings changed.")
    return True


def _run(config, path, state):
    stop = path.with_name("stop")
    binding, url = _settings(config)
    if binding != state["binding"]:
        raise connection.ConfigurationError("Settings changed before monitoring started.")
    tracker = _Tracker(state["stall_minutes"])
    while _check(config, path, state):
        try:
            status = connection.status(config)
            if status.get("identity_verified") is not True or status.get("model") != "X2D":
                raise printer.IdentityError("Unexpected printer.")
        except (printer.IdentityError, printer.AuthenticationError, connection.ConfigurationError):
            raise
        except (OSError, RuntimeError):
            status = None
        if not _check(config, path, state):
            return
        kinds, snapshot = tracker.sample(status, time.monotonic())
        state.update(last_poll=_timestamp(), latest=snapshot)
        events = [{"time": state["last_poll"], "kind": kind, "message": _MESSAGES[kind], **snapshot}
                  for kind in kinds]
        if events:
            state["events"] = (state["events"] + events)[-_HISTORY:]
        connection._write(path, state)
        if url and events and _check(config, path, state):
            ok = _notify(url, events)
            if not _owns(path, state):
                return
            for event in events:
                event["delivery"] = "accepted" if ok else "failed"
            connection._write(path, state)
        for _ in range(state["interval_seconds"]):
            if stop.exists():
                return
            time.sleep(1)


def _worker(config, path):
    state = connection._config(path)
    try:
        _run(config, path, state)
    except (connection.ConfigurationError, printer.IdentityError, printer.AuthenticationError):
        state["error"] = "Monitoring stopped. Check pairing, permissions and notification settings before restarting."
    except Exception:
        state["error"] = "Monitoring stopped unexpectedly. Check the connector and restart the watch."
    state["ended"] = _timestamp()
    if _owns(path, state):
        connection._write(path, state)


def _launch(config, path, lease):
    env = {key: os.environ[key] for key in ("HOME", "PATH", "TMPDIR", "BAMBU_STUDIO_DATA",
                                            "BAMBU_MCP_HOME", "CFFIXED_USER_HOME") if key in os.environ}
    proc = subprocess.Popen(
        [sys.executable, "-I", str(Path(__file__).resolve()), str(config.absolute()), str(path.absolute())],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        start_new_session=True, pass_fds=(lease,), env=env,
    )
    # Reap an exited monitor even if this client stays open. The child can outlive this client.
    threading.Thread(target=proc.wait, daemon=True).start()


def _manage(config, path, lease, running, action, interval, stall, limit):
    stop = path.with_name("stop")
    if action == "stop" and running:
        # An in-flight read or notification can finish. Never signal a PID that could have been recycled.
        connection._write(stop, {})
    if action == "start":
        binding, url = _settings(config)
        if not running:
            stop.unlink(missing_ok=True)
            state = dict(watch_id=secrets.token_hex(16), binding=binding, started=_timestamp(), interval_seconds=interval,
                         stall_minutes=stall, webhook_configured=bool(url), events=[])
            connection._write(path, state)
            _launch(config, path, lease)
            running = True
    state = connection._config(path)
    if state:
        try:
            same = _settings(config)[0] == state.get("binding")
        except (connection.ConfigurationError, OSError):
            same = False
        if not same:
            if action == "start":
                raise ValueError("Settings changed. Stop the previous watch and wait for it to exit before restarting.")
            return {"running": running, "status": "stopping" if running else "interrupted", "events": [],
                    "note": "Pairing or settings changed. Previous observations are hidden. Restart the watch."}
    if running:
        phase = "stopping" if stop.exists() else ("watching" if state.get("last_poll") else "starting")
    elif state.get("error") or (state and not state.get("ended")):
        phase = "interrupted"
    else:
        phase = "stopped"
    result = {k: state[k] for k in ("started", "ended", "interval_seconds", "stall_minutes",
                                    "webhook_configured", "last_poll", "latest", "error") if k in state}
    if result.get("last_poll"):
        age = max(0, int(time.time() - datetime.fromisoformat(result["last_poll"]).timestamp()))
        result.update(poll_age_seconds=age, stale=not running or age > result["interval_seconds"] + 90)
    return {**result, "running": running, "status": phase, "events": state.get("events", [])[-limit:]}


def manage(config: Path, cache: Path, action: str, interval: int, stall: int, limit: int):
    if action not in {"start", "status", "events", "stop"}:
        raise ValueError("Use start, status, events or stop.")
    for name, value, low, high in (("interval_seconds", interval, 20, 900),
                                   ("stall_minutes", stall, 5, 360), ("limit", limit, 1, _HISTORY)):
        if type(value) is not int or not low <= value <= high:
            raise ValueError(f"{name} must be a whole number from {low} to {high}.")
    folder = cache / "watch"
    for directory in (cache, folder):
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        st = directory.lstat()
        if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o022:
            raise ValueError("Monitoring requires private cache directories owned by your account.")
    path = folder / "watch.json"
    with connection._locked(path):
        fd = os.open(folder / "lease", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or st.st_nlink != 1:
                raise ValueError("Invalid monitoring lock.")
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                running = False
            except BlockingIOError:
                running = True
            return _manage(config, path, fd, running, action, interval, stall, limit)
        finally:
            # Close our reference without unlocking the open file description inherited by the worker.
            os.close(fd)


if __name__ == "__main__":
    _worker(Path(sys.argv[1]), Path(sys.argv[2]))
