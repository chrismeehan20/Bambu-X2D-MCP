"""Interrupted Studio first review only. Never resume previously offered documents."""
import os
import time
from types import SimpleNamespace

import pytest

from bambu_mcp import mac_desk, server as api


def desktop(rows):
    """Only a read-only, on-screen title inventory. No Accessibility, input or activation APIs."""
    desk = object.__new__(mac_desk.MacDesk)
    desk._studio_pids = lambda: [11, 12]

    def visible(options, window):
        assert options == 3 and window == 0
        return rows

    desk.quartz = SimpleNamespace(kCGWindowListOptionOnScreenOnly=1, kCGWindowListExcludeDesktopElements=2,
                                  kCGNullWindowID=0, CGWindowListCopyWindowInfo=visible)
    return desk


@pytest.mark.parametrize("problem", ["", "duplicate", "old", "directory", "name", "new_job", "modified",
                                     "symlink", "offered", "dispatched", "recent_job", "different_process"])
def test_resume_only_verified_unoffered_preview(tmp_path, problem):
    latest = tmp_path / "HAMMER-Caps.gcode.3mf"
    latest.write_bytes(b"review contents")
    existing = tmp_path / "MATTER-Caps.gcode.3mf"
    existing.write_bytes(latest.read_bytes())
    pending = {"preview_sha256": api.ws.digest(latest), "previous": None}
    status = {}
    if problem == "old":
        os.utime(existing, (time.time() - 700,) * 2)
    if problem == "directory":
        existing = tmp_path / "other" / existing.name
        existing.parent.mkdir()
        existing.write_bytes(latest.read_bytes())
    if problem == "modified":
        existing.write_bytes(b"stale print")
    if problem == "name":
        existing = existing.rename(tmp_path / "MATTER-Caps2.gcode.3mf")
    if problem == "new_job":
        existing = latest
    if problem == "symlink":
        existing.unlink()
        existing.symlink_to(latest)
    if problem == "offered":
        existing.with_suffix(".offered").touch()
    if problem == "dispatched":
        pending["previous"] = "MATTER-Caps"
    if problem == "recent_job":
        status["job"] = "MATTER-Caps.gcode"
    processes = [(0 if problem == "different_process" else 11, str(existing)), (17, None)]
    if problem == "duplicate":
        processes.append((12, str(existing)))
    desk = desktop([{"kCGWindowOwnerPID": 11, "kCGWindowName": "MATTER-Caps.gcode - Bambu Studio"}])
    result = api._interrupted_review(latest, pending, status, processes, desk)
    assert result == (None if problem else (11, "MATTER-Caps", existing))
    assert not getattr(desk, "_review_title", "")


@pytest.mark.parametrize("titles", [
    [], [(11, "Different.gcode")], [(11, "* MATTER-Caps.gcode")], [(11, "MATTER-Caps-copy.gcode")],
    [(12, "MATTER-Caps.gcode")], [(11, "Different"), (12, "MATTER-Caps")],
    [(11, "MATTER-Caps.gcode"), (12, "MATTER-Caps")], [(11, "MATTER-Caps"), (11, "MATTER-Caps.gcode.3mf")],
])
def test_stale_launch_arguments_do_not_bind_or_discard_fresh_preview(tmp_path, titles):
    fresh, prior = (tmp_path / f"{code}-Caps.gcode.3mf" for code in ("HAMMER", "MATTER"))
    for path in (fresh, prior):
        path.write_bytes(b"same contents")
    rows = [{"kCGWindowOwnerPID": pid, "kCGWindowName": title} for pid, title in titles]
    desk = desktop(rows)
    pending = {"preview_sha256": api.ws.digest(fresh), "previous": None}
    assert api._interrupted_review(fresh, pending, {}, [(11, str(prior))], desk) is None
    assert desk._document_pids([11, 12]) == [11, 12]
    assert fresh.read_bytes() == prior.read_bytes()
    rows[:] = [{"kCGWindowOwnerPID": 12, "kCGWindowName": fresh.name}]
    desk.bind_document("HAMMER-Caps")
    assert desk._document_pids([11, 12]) == [12]
