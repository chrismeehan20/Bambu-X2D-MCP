"""Studio review recovery through the shared MCP tool. No live clients, windows or printers."""
import asyncio
import json
from pathlib import Path

import pytest
from PIL import Image

from bambu_mcp import studio_ui as ui
from test_control_safety import studio_offer
from test_x2d7 import Desk, printer, quick
from test_x2d_regressions import api, checked


@pytest.fixture
def preview(api, printer, monkeypatch):
    printer.status["only_bambu_apps_may_control"] = True
    desk, jobs = Desk(), []

    def load(path):
        job = path.name.removesuffix(".gcode.3mf")
        jobs.append(job)
        desk.open = [ui.Window(7, job, 0, 0, 1200, 800)]
        return "loaded", ""

    monkeypatch.setattr(api, "_desk", lambda: desk)
    monkeypatch.setattr(api.slicer, "open_in_studio", load)
    return desk, jobs


def test_recovery_instructions_reach_clients_with_and_without_skill(api):
    skill = Path(__file__).parents[1] / "skills/bambu-x2d/SKILL.md"
    for source in (api.mcp.instructions, skill.read_text()):
        text = " ".join(source.replace("`", "").split())
        assert "not_started" in text and "do not retry automatically" in text
        assert "printer_status" in text and "expected_job" in text and "request a fresh review" in text
    assert "Never retry automatically" in api.start_print.__doc__


@pytest.mark.parametrize("reason", ["plate_disabled", "plate_focus", "dialog_timeout", "plate_unconfirmed"])
def test_pre_send_failure_over_mcp_returns_picture_and_actionable_reason(api, printer, preview, monkeypatch, reason):
    desk, jobs = preview

    def blocked(main, *, deadline):
        desk.log.append(main.title)
        raise ui.PrintDialogBlocked(reason, "Check the toolbar.", Image.new("RGB", (128, 24)))

    monkeypatch.setattr(desk, "open_print_plate", blocked)
    result = asyncio.run(api.mcp.call_tool("start_print", {"project": "Sample"}))
    content = result.content if hasattr(result, "content") else result
    assert [item.type for item in content] == ["image", "text"]
    reply = json.loads(content[-1].text)
    assert reply["status"] == "not_started" and reply["retry_automatically"] is False
    assert reply["reason"] == reason and reply["problem"] == "Check the toolbar."
    assert desk.log == jobs == [reply["expected_job"]]
    assert "printer_status" in reply["next_step"] and "green Print plate" in reply["next_step"]
    assert "request a fresh review" in reply["next_step"] and "chat approval" in reply["next_step"]
    assert "confirm" not in reply and not api._pending and not printer.sent and not printer.files
    if reason in {"dialog_timeout", "plate_unconfirmed"}:
        assert "one minute" in reply["next_step"]
        files = list((api.WORKSPACE / "Sample/review").glob("*.3mf"))
        held = api.start_print("Sample")[-1]
        assert held["reason"] == "review_hold" and "expected_job" not in held and "one minute" in held["next_step"]
        assert desk.log == jobs == [reply["expected_job"]]
        assert list((api.WORKSPACE / "Sample/review").glob("*.3mf")) == files


@pytest.mark.parametrize("result,detail", [
    ("blocked", "Studio lost focus"),
    ("needs_answer", "Save changes?"),
    ("needs_answer", ui.PRESET_TITLE),
])
def test_failed_file_open_has_no_expected_job_or_approval(api, printer, preview, monkeypatch, result, detail):
    desk, _ = preview
    monkeypatch.setattr(api.slicer, "open_in_studio", lambda path: (result, detail))
    reply = api.start_print("Sample")[-1]
    assert reply["reason"] == "preview_blocked" and detail in reply["problem"]
    assert reply["status"] == "not_started" and "expected_job" not in reply and "confirm" not in reply
    assert "Do not reopen" in reply["next_step"]
    assert ("studio_preset_update" in reply["next_step"]) == (detail == ui.PRESET_TITLE)
    assert not desk.log and not api._pending and not printer.sent


def test_failed_confirmation_needs_new_user_request_and_new_approval(api, printer, monkeypatch, quick):
    desk, path, code = studio_offer(api, printer, monkeypatch)

    def blocked(main, *, deadline):
        raise ui.PrintDialogBlocked("dialog_timeout", "No Send dialog.")

    monkeypatch.setattr(desk, "open_print_plate", blocked)
    reply = api.start_print("Sample", confirm=code)[-1]
    assert reply["expected_job"] == path.name.removesuffix(".gcode.3mf")
    assert reply["status"] == "not_started" and reply["reason"] == "dialog_timeout"
    assert not api._pending and not printer.sent and not printer.files
    with pytest.raises(api.ToolError, match="unknown, used"):
        api.start_print("Sample", confirm=code)
    assert api.start_print("Sample")[-1]["reason"] == "review_hold"


def test_other_client_hold_blocks_an_existing_studio_approval(api, printer, monkeypatch, quick):
    desk, _, code = studio_offer(api, printer, monkeypatch)
    actions = list(desk.log)
    api.print_guard.hold_review(api.WORKSPACE, api._pending[code]["sha256"])
    result = api.start_print("Sample", confirm=code)[-1]
    assert result["reason"] == "review_hold" and "expected_job" not in result
    assert desk.log == actions and not api._pending and not printer.sent


def test_studio_hold_does_not_block_developer_mode(api, printer):
    digest = api.ws.digest(api.ws.current_slice(api.WORKSPACE / "Sample", 1))
    api.print_guard.hold_review(api.WORKSPACE, digest)
    code = api.start_print("Sample")[-1]["confirm"]
    assert api.start_print("Sample", confirm=code)[-1]["status"] == "started"
    assert printer.commands() == ["project_file"]


def test_unexpected_prompt_and_post_click_uncertainty_stay_distinct(api, printer, quick, monkeypatch):
    desk, path, code = studio_offer(api, printer, monkeypatch)
    warning = ui.Window(7, "Warning", 0, 0, 280, 140)
    desk.open.append(warning)
    reply = api.start_print("Sample", confirm=code)[-1]
    assert reply["status"] == "not_started" and reply["retry_automatically"] is False
    assert "Warning" in reply["problem"] and reply["expected_job"] == path.name.removesuffix(".gcode.3mf")
    assert not any(isinstance(item, tuple) for item in desk.log)

    desk, path, code = studio_offer(api, printer, monkeypatch)
    desk.after_click = [warning]
    result = api.start_print("Sample", confirm=code)[-1]
    assert result["status"] == "not_confirmed" and result["sent_as"] == path.name.removesuffix(".gcode.3mf")
    assert "printer_status" in result["next_step"] and "Don't send it again" in result["next_step"]
    assert "before Send" not in result["next_step"] and not printer.sent and not printer.files
