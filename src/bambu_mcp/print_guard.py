"""Bind one print offer to the reviewed inputs. Coordinate starts across local MCP processes."""
from __future__ import annotations

import hashlib
import json
import logging
import re
import tempfile
import time
from pathlib import Path

from . import control, workspace as ws

WAIT_SECONDS = 240
REVIEW_HOLD_SECONDS = 60


def _hold_path(workspace: Path, digest: str) -> Path:
    # A regenerated review gets a different job name. Scope the pause to the actual slice.
    key = hashlib.sha256(digest.encode()).hexdigest()
    return ws.private_dir(workspace / ".locks") / ("review-" + key)


def hold_review(workspace: Path, digest: str) -> None:
    """Pause other clients after an uncertain Print plate click. Caller holds .studio-window."""
    try:
        marker = _hold_path(workspace, digest)
        with tempfile.TemporaryDirectory(dir=marker.parent) as folder:
            tmp = Path(folder) / "hold"
            tmp.touch(mode=0o600)
            tmp.replace(marker)
    except (OSError, ValueError) as exc:
        # Preserve the original failure and its recovery instructions even on a full disk.
        logging.getLogger("bambu_mcp.print_dialog").warning("Could not record review pause (%s)", type(exc).__name__)


def check_review_hold(workspace: Path, digest: str) -> None:
    """Do not replay a timed-out click via a new offer, even from another client."""
    from .studio_ui import PrintDialogBlocked
    marker = _hold_path(workspace, digest)
    try:
        remaining = marker.lstat().st_mtime + REVIEW_HOLD_SECONDS - time.time()
    except FileNotFoundError:
        return
    if remaining > 0:
        raise PrintDialogBlocked("review_hold", "A recent Print plate click for this slice is unconfirmed. "
                                 "Check the printer and Studio for a delayed dialog. No new click was made.")
    marker.unlink(missing_ok=True)


def route(status: dict) -> str:
    restricted = status.get("only_bambu_apps_may_control")
    if restricted is True:
        return "studio"
    if restricted is not False:
        raise control.ControlError("The printer didn't report its control mode. Run health_check or print manually in Studio.")
    if status.get("usb_drive") is not True:
        raise control.ControlError("Direct printing needs a confirmed USB drive. Check the drive on the printer or use Studio.")
    return "direct"


def job_name(code: str, project: str) -> str:
    slug = re.sub(r"[^A-Za-z0-9._-]+", "-", project).strip(".-")[:30] or "X2D"
    return f"{code}-{slug}"


def matches(job: str, reported) -> bool:
    # Ignore the known file suffix only. A code inside a different title is insufficient.
    return reported in (job, job + ".gcode", job + ".gcode.3mf", job + ".3mf")


def signature(check: dict, loaded: list[dict]) -> str:
    """Freeze what was shown, plus physical reel identity and routing when available."""
    slots = {row["spool"] for row in check["filaments"]}
    keys = ("slot", "spool_id", "feeds", "type", "name", "color", "filament_id", "nozzle_temp_range", "remaining_grams")
    selected = [{key: s.get(key) for key in keys} for s in loaded if s["slot"] in slots]
    data = [check["revision"], check["filaments"], check["notes"], check["sliced_for_plate"], check["printer"],
            sorted(selected, key=lambda s: s["slot"])]
    return hashlib.sha256(json.dumps(data, sort_keys=True, allow_nan=False).encode()).hexdigest()


class Dispatch:
    """One per paired serial in the shared workspace. Call begin/finish under the printer lock.

    Record the attempt before sending. A lost reply or a crashed client leaves a brief hold
    even if the next status still says idle. Prior offers expire after any intervening start.
    """

    def __init__(self, workspace: Path, serial: str):
        self.path = ws.private_dir(workspace / ".starts") / (hashlib.sha256(serial.encode()).hexdigest() + ".json")

    def previous(self) -> str | None:
        try:
            record = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        if record["until"] > time.time():
            raise control.ControlError("An earlier start may still be in progress. Check the printer. Wait up to four "
                                       "minutes and get a new confirmation before attempting another start.")
        return record["job"]

    def _write(self, job, until):
        with tempfile.TemporaryDirectory(dir=self.path.parent) as folder:
            tmp = Path(folder) / "start.json"
            tmp.write_text(json.dumps({"job": job, "until": until}), encoding="utf-8")
            tmp.replace(self.path)

    def begin(self, pending):
        if self.previous() != pending["previous"]:
            raise control.ControlError("Another print was sent since this review. Check the printer and start again.")
        self._write(pending["job"], time.time() + WAIT_SECONDS)

    def finish(self, job):
        if json.loads(self.path.read_text(encoding="utf-8"))["job"] == job:
            self._write(job, 0)
