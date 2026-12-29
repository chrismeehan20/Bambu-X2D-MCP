"""Chat-only workflows. Do not access a printer, interact with real windows or invoke approval dialogs."""
from pathlib import Path
import json
import sys
import zipfile

import pytest

from bambu_mcp import confirm, connection, health, threemf as mf
from test_control_safety import configure, studio_offer
from test_everyday_projects import CUSTOM, add, events
from test_x2d7 import printer, offer, quick
from test_x2d_regressions import api, checked, make_project


@pytest.fixture
def no_mac(monkeypatch):
    def unexpected(*args, **kwargs):
        pytest.fail("attempted to ask for local approval")
    monkeypatch.setattr(confirm, "before_print", unexpected)
    monkeypatch.setattr(confirm, "on_this_mac", unexpected)


def test_fresh_setup_and_absent_keys_agree():
    example = json.loads((Path(__file__).parents[1] / "config.json.example").read_text())
    for cfg in ({}, example):
        assert not connection.may_control(cfg)
        for flag in ("confirm_print_on_mac", "confirm_custom_gcode"):
            assert not connection.needs_local_confirmation(cfg, flag)
            for malformed in (None, 0, "false", [], {}):
                assert connection.needs_local_confirmation({flag: malformed}, flag)
        result = health._print_confirmation(cfg, False)
        assert result["status"] == health.OK and "chat" in result["detail"]


def test_headless_developer_print_has_no_local_prompt(api, printer, no_mac):
    configure(api, allow_gui=False)
    assert "in chat" in api.check_print("Sample")["next_step"]
    card = offer(api)[-1]
    assert card["confirm_on_mac"] is False and "dialog" not in card["next_step"]
    assert not printer.sent
    assert api.start_print("Sample", confirm=card["confirm"])[0]["status"] == "started"
    assert printer.commands() == ["project_file"]


def test_regular_mode_uses_studio_without_an_approval_dialog(api, printer, quick, monkeypatch, no_mac):
    desk, path, code = studio_offer(api, printer, monkeypatch)
    assert not printer.sent and not [item for item in desk.log if isinstance(item, tuple)]
    click = desk.click
    def start(*args, **kwargs):
        click(*args, **kwargs)
        printer.status.update(state="RUNNING", job=path.name)
    desk.click = start
    assert api.start_print("Sample", confirm=code)[-1]["status"] == "started"
    assert len([item for item in desk.log if isinstance(item, tuple)]) == 1
    assert not printer.files and not printer.sent


def test_permission_guidance_covers_clients_with_and_without_the_skill(api):
    skill = Path(__file__).parents[1] / "skills/bambu-x2d/SKILL.md"
    for source in (api.mcp.instructions, skill.read_text()):
        text = " ".join(source.replace("`", "").split())
        assert "control_print immediately" in text
        assert "General screen control is limited to diagnosis and navigation" in text
        assert "explicit consent" in text and "Never use it to grant permissions" in text
        assert "start prints only through start_print" in text
        assert "fresh start_print review and new chat approval" in text


@pytest.mark.parametrize("after_review", [False, True])
def test_missing_studio_permission_cannot_authorize_a_send(api, printer, quick, monkeypatch, no_mac, after_review):
    printer.status.update(only_bambu_apps_may_control=True)
    code = ""
    if after_review:
        desk, _, code = studio_offer(api, printer, monkeypatch)
        monkeypatch.setattr(desk, "click", lambda *_: pytest.fail("unexpected Studio click"))

    def denied():
        raise api.control.ControlError("Missing Accessibility permission")

    monkeypatch.setattr(api, "_desk", denied)
    with pytest.raises(api.ToolError, match="Missing Accessibility permission"):
        api.start_print("Sample", confirm=code)
    assert not api._pending and not printer.files and not printer.sent
    if after_review:
        monkeypatch.setattr(api, "_desk", lambda: desk)
        with pytest.raises(api.ToolError, match="unknown, used"):
            api.start_print("Sample", confirm=code)


@pytest.mark.parametrize("local", [False, True])
def test_approval_setting_change_voids_existing_confirmation(api, printer, no_mac, local):
    configure(api, confirm_print_on_mac=local)
    code = offer(api)[-1]["confirm"]
    configure(api, confirm_print_on_mac=not local)
    with pytest.raises(api.ToolError, match="changed"):
        api.start_print("Sample", confirm=code)
    assert not printer.files and not printer.sent and code not in api._pending


@pytest.mark.parametrize("allow", [True, False])
def test_upgrade_changes_only_confirmations_and_epoch(api, printer, monkeypatch, allow):
    configure(api, confirm_print_on_mac=True, confirm_custom_gcode=True, allow_control=allow, other={"keep": 1})
    before = api._config()
    monkeypatch.setattr(sys, "argv", ["run_server.py", "--chat-only"])
    monkeypatch.setattr("builtins.input", lambda *_: pytest.fail("no terminal prompt"))
    api.main()
    after = api._config()
    assert after["control_epoch"] and after == {**before, "confirm_print_on_mac": False,
                                              "confirm_custom_gcode": False, "control_epoch": after["control_epoch"]}
    api.main()
    assert api._config() == after


def test_complete_review_needed_even_if_text_known(api, no_mac):
    source = make_project(api).path
    add(source, **{mf.LAYER_EVENTS: events(CUSTOM, {**CUSTOM, "top_z": "7"})})
    approval = ["plate 1, 4 mm: M104 S299", "plate 1, 7 mm: M104 S299"]
    for supplied in (approval, approval[:1]):
        reply = api.import_project(str(source), "Reviewed", approve_custom_gcode=supplied)
        assert reply["status"] == "needs_approval" and not reply["confirm_on_mac"]
        assert "dialog" not in reply["next_step"]
        assert [e["approve_with"] for e in reply["custom_gcode"]] == approval
    assert api.import_project(str(source), "Reviewed", approve_custom_gcode=approval)["project"] == "Reviewed"
    assert not api._import_reviews.get(api.WORKSPACE / "Reviewed")


@pytest.mark.parametrize("change", ["source", "destination", "expired"])
def test_import_approval_cannot_transfer(api, no_mac, monkeypatch, change):
    source = make_project(api).path
    add(source, **{mf.LAYER_EVENTS: events(CUSTOM)})
    dest = "Reviewed"
    reply = api.import_project(str(source), dest)
    approvals = [e["approve_with"] for e in reply["custom_gcode"]]
    if change == "source":
        with zipfile.ZipFile(source, "a") as z:
            z.comment = b"different archive"
    elif change == "destination":
        dest = "Another"
    else:
        now = api.time.monotonic()
        monkeypatch.setattr(api.time, "monotonic", lambda: now + api.CONFIRM_SECONDS + 1)
    assert api.import_project(str(source), dest, approve_custom_gcode=approvals)["status"] == "needs_approval"
    assert not (api.WORKSPACE / dest).exists()


def test_lost_approvals_stop_a_previously_sliced_job(api, checked, printer, no_mac):
    path, _ = checked
    folder = api.WORKSPACE / "Sample"
    add(folder / "project.3mf", **{mf.LAYER_EVENTS: events(CUSTOM)})
    # Link the simulated slice to this project revision. There is no G-code approval on disk.
    manifest = folder / "current-slice.json"
    manifest.write_text(json.dumps({**json.loads(manifest.read_text()), "source": api.ws.digest(folder / "project.3mf")}))
    for call in (lambda: api.start_print("Sample"), lambda: api.check_print("Sample"),
                 lambda: api.open_in_bambu_studio("Sample"), lambda: api.export_project("Sample", "copy.3mf", sliced=True),
                 lambda: api.open_sliced_file(str(path))):
        with pytest.raises(api.ToolError, match="hasn't been approved"):
            call()
    assert not printer.sent and not printer.files
