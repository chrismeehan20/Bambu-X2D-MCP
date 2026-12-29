"""The preset action requires a separate decision for one inspected dialog."""
from contextlib import contextmanager
from types import SimpleNamespace

import pytest
from mcp.server.mcpserver.exceptions import ToolError
from PIL import Image

from bambu_mcp import studio_ui as ui
from test_x2d7 import Desk, api, checked, printer, quick


@pytest.fixture
def prompt(api, printer, monkeypatch):
    events = []

    @contextmanager
    def return_focus():
        events.append("capture")
        try:
            yield
        finally:
            events.append("restore")

    desk = SimpleNamespace(return_focus=return_focus)
    dialog = ui.Window(32, ui.PRESET_TITLE, 0, 0, 713, 589)
    seen = SimpleNamespace(dialog=dialog, version="1.2.3.4", notes="Example notes")
    monkeypatch.setattr(api, "_desk", lambda: desk)
    monkeypatch.setattr(api, "_preset_choices", {})

    def inspect(d, pid):
        assert d is desk and pid in (None, 32)
        events.append("inspect")
        return seen, Image.new("RGB", (32, 24))

    def choose(d, r, action, until, check):
        assert d is desk and r is seen
        check()
        events.append(action)
        return {"status": "cancelled" if action == "cancel" else "install_requested"}

    monkeypatch.setattr(api.studio_update, "inspect", inspect)
    monkeypatch.setattr(api.studio_update, "choose", choose)
    return events


@pytest.mark.parametrize("action", ["cancel", "install"])
def test_dialog_choice_is_independent_and_one_use(api, printer, prompt, action):
    picture, review = api.studio_preset_update(process_id=32)
    assert prompt == ["capture", "inspect", "restore"]
    assert picture.data.startswith(b"\x89PNG") and review["choices"] == ["Install", "Cancel"]
    assert review["release_notes"] == "Example notes" and review["version"] == "1.2.3.4"
    assert review["status"] == "waiting_for_choice" and not printer.sent
    with pytest.raises(ToolError, match="unknown"):
        api.start_print("Sample", confirm=review["confirm"])
    api._pending["sample"] = {"different": True}
    api.studio_preset_update(action, review["confirm"])
    assert prompt[-3:] == ["capture", action, "restore"] and not printer.sent
    assert ("sample" in api._pending) == (action == "cancel")
    with pytest.raises(ToolError, match="used"):
        api.studio_preset_update(action, review["confirm"])
    assert prompt.count(action) == 1


@pytest.mark.parametrize("problem", ["expired", "wrong_pid", "new_review", "no_code", "wrong_action", "disabled"])
def test_update_requires_current_choice_for_same_prompt(api, printer, prompt, problem, monkeypatch):
    token = api.studio_preset_update()[-1]["confirm"]
    if problem == "expired":
        monkeypatch.setattr(api.time, "monotonic", lambda: 10**10)
    if problem == "new_review":
        api.studio_preset_update()
    if problem == "disabled":
        monkeypatch.setattr(api, "_config", lambda: {"allow_control": False})
    with pytest.raises(ToolError):
        api.studio_preset_update("inspect" if problem == "wrong_action" else "install",
                                 "" if problem == "no_code" else token, 42 if problem == "wrong_pid" else None)
    assert not printer.sent and not set(prompt) & {"install", "cancel"}


def test_no_prompt_clears_pending_choice(api, printer, prompt, monkeypatch):
    api.studio_preset_update()
    monkeypatch.setattr(api.studio_update, "inspect", lambda *_: (None, None))
    assert api.studio_preset_update()[-1]["status"] == "no_prompt"
    assert not api._preset_choices


def test_print_blocked_by_preset_routes_to_chat_without_answering(api, printer, quick, monkeypatch):
    printer.status["only_bambu_apps_may_control"] = True
    desk = Desk()

    def open_with_prompt(path):
        title = path.name.removesuffix(".gcode.3mf")
        desk.open = [ui.Window(32, title, 0, 0, 1200, 800), ui.Window(32, ui.PRESET_TITLE, 0, 0, 713, 589)]
        return "opened", ""

    monkeypatch.setattr(api, "_desk", lambda: desk)
    monkeypatch.setattr(api.slicer, "open_in_studio", open_with_prompt)
    result = api.start_print("Sample")[-1]
    assert result["status"] == "not_started" and result["preset_review"] == {"process_id": 32}
    assert "studio_preset_update" in result["next_step"]
    assert not desk.log and not api._pending and not printer.sent
