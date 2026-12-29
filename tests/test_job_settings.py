"""Print settings and explicit spool selection. Synthetic reports, files and Studio UI only."""
import asyncio
import json
from dataclasses import replace

import pytest
from PIL import ImageDraw

from bambu_mcp import control, preflight, studio_ui as ui
from test_ui_safety import EXPECTED, JOB, NAME, Verified
from test_x2d7 import MAIN, SEND, printer, quick
from test_x2d_regressions import api, checked


@pytest.fixture
def pair(api, printer, monkeypatch):
    trays = printer.status["ams"][0]["trays"]
    trays.append({**trays[0], "slot": "A2", "spool_id": "second"})
    # This shared synthetic slice normally omits the manufacturer's material ID.
    summarize = api.slicer.summarize_sliced

    def with_grade(path):
        result = summarize(path)
        result["plates"][0]["filaments"][0]["filament_id"] = "GFA00"
        return result

    monkeypatch.setattr(api.slicer, "summarize_sliced", with_grade)
    return printer


def test_choose_then_review_and_start(api, pair):
    result = api.select_ams_slots("Sample", {"1": "a2"})
    assert result["ready"] and result["filaments"][0]["spool"] == "A2"
    assert result["start_print_arguments"] == {"project": "Sample", "plate": 1, "ams_slots": {"1": "A2"}}
    assert api.check_print("Sample")["filaments"][0]["spool"] == "A1"  # no sticky state
    assert api.check_print("Sample", ams_slots={"1": "A2"})["filaments"][0]["spool"] == "A2"
    card = api.start_print(**result["start_print_arguments"], bed_leveling="on",
                           flow_calibration=False, timelapse=True)[-1]
    assert not pair.files and not pair.sent
    assert card["print_options"] == {"bed_leveling": "on", "flow_calibration": "off", "timelapse": "on"}
    assert card["filaments"][0]["spool"] == "A2" and not card["confirm_on_mac"]
    assert api.start_print("Sample", confirm=card["confirm"])[0]["status"] == "started"
    body, = pair.sent
    assert body["ams_mapping"] == [1] and body["ams_mapping2"] == [{"ams_id": 0, "slot_id": 1}]
    assert body["bed_leveling"] is True and body["auto_bed_leveling"] == 1
    assert body["flow_cali"] is False and body["extrude_cali_flag"] == 0
    assert body["timelapse"] is True


@pytest.mark.parametrize("amap", [{}, {"1": "external"}, {"1": "A5"}, {"1": "2"}, {"2": "A1"},
                                   {"0": "A1"}, {"-1": "A1"}, {"01": "A1"}, {"1": 2}])
def test_unknown_reference_cannot_fall_back_to_auto(api, pair, amap):
    with pytest.raises(api.ToolError):
        api.select_ams_slots("Sample", amap)
    with pytest.raises(api.ToolError):
        api.start_print("Sample", ams_slots=amap)
    assert not api._pending and not pair.sent and not pair.files


@pytest.mark.parametrize("bad", ["missing", "different feed", "different type", "different grade", "short", "unknown grade"])
def test_requested_slot_has_to_pass_the_same_checks(api, pair, bad):
    trays = pair.status["ams"][0]["trays"]
    if bad == "missing":
        trays.pop()
    elif bad == "different feed":
        pair.status["ams"].append({"feeds_nozzle": "auxiliary", "trays": [trays.pop()]})
    elif bad == "different type":
        trays[1]["type"] = "PETG"
    elif bad == "different grade":
        trays[1]["filament_id"] = "GFA01"
    elif bad == "unknown grade":
        trays[1]["filament_id"] = None
    else:
        trays[1]["remaining_grams"] = 1
    assert api.check_print("Sample")["ready"]
    result = api.select_ams_slots("Sample", {"1": "A2"})
    assert not result["ready"] and "start_print_arguments" not in result
    assert api.start_print("Sample", ams_slots={"1": "A2"})[-1]["status"] == "not_ready"
    assert not api._pending and not pair.sent and not pair.files


@pytest.mark.parametrize("slot,expected", [("ht-a", "HT-A"), ("external_main", "external spool (main nozzle)"),
                                          ("external_auxiliary", "external spool (auxiliary nozzle)")])
def test_full_slot_names(api, slot, expected):
    assert api._requested_slots({"1": slot}) == {1: expected}


def test_partial_pins_and_shared_amounts():
    need = {"slot": 1, "grams": 6, "type": "PLA", "color": "#FFFFFF", "nozzle": "main", "filament_id": "GFA00"}
    stock = {**need, "slot": "A1", "feeds": "main", "remaining_grams": 10}
    filaments = [need, {**need, "slot": 3}]
    spools = [stock, {**stock, "slot": "A2"}]
    rows, problems, unknown = preflight.match_spools(filaments, spools, slots={3: "A1"})
    assert not problems and not unknown
    assert [row["spool"] for row in rows] == ["A2", "A1"]
    _, problems, _ = preflight.match_spools(filaments, spools, slots={1: "A1", 3: "A1"})
    assert any("12.0 g required" in p for p in problems)


@pytest.mark.parametrize("options", [{"ams_slots": {"1": "A1"}}, {"timelapse": True}, {"bed_leveling": False},
                                     {"flow_calibration": "on"}])
def test_settings_cannot_change_at_confirmation(api, pair, options):
    card = api.start_print("Sample", ams_slots={"1": "A2"}, bed_leveling=True, timelapse=False)[-1]
    with pytest.raises(api.ToolError, match="changed"):
        api.start_print("Sample", confirm=card["confirm"], **options)
    assert not api._pending and not pair.files and not pair.sent


def test_change_to_selected_spool_after_upload(api, pair, monkeypatch):
    def upload(*a):
        pair.upload(*a)
        pair.status["ams"][0]["trays"][1]["spool_id"] = "a different spool"

    monkeypatch.setattr(control, "upload", upload)
    code = api.start_print("Sample", ams_slots={"1": "A2"})[-1]["confirm"]
    with pytest.raises(api.ToolError, match="changed"):
        api.start_print("Sample", confirm=code)
    assert pair.files and not pair.sent


def test_existing_defaults_and_explicit_auto(api, pair):
    card = api.start_print("Sample")[-1]
    assert card["print_options"] == {"bed_leveling": "auto", "flow_calibration": "auto", "timelapse": "off"}
    assert api.start_print("Sample", confirm=card["confirm"])[0]["status"] == "started"
    body = pair.sent[0]
    assert body["auto_bed_leveling"] == body["extrude_cali_flag"] == 2
    assert body["bed_leveling"] is body["flow_cali"] is body["timelapse"] is False
    assert control._option_fields({"flow_calibration": "auto"}) == control._option_fields({})


def test_mcp_accepts_slot_names_and_switches(api, pair):
    out = asyncio.run(api.mcp.call_tool("start_print", {
        "project": "Sample", "ams_slots": {"1": "A2"}, "bed_leveling": False,
        "flow_calibration": "auto", "timelapse": True}))
    content = out.content if hasattr(out, "content") else out
    card = json.loads(content[-1].text)
    assert card["print_options"]["bed_leveling"] == "off"
    assert card["filaments"][0]["spool"] == "A2"
    assert not pair.files and not pair.sent


@pytest.mark.parametrize("values", [{"flow_calibration": "no"}, {"bed_leveling": "yes"}, {"timelapse": 1},
                                    {"timelapse": "false"}])
def test_bad_switches(api, pair, values):
    with pytest.raises(api.ToolError):
        api.start_print("Sample", **values)
    assert not pair.files and not pair.sent and not api._pending


PICKER = ui.Window(7, "AMS Slots", 30, 100, 280, 100)


class SettingsDesk(Verified):
    """A fake Studio UI with a slot picker and three option groups."""

    def __init__(self):
        super().__init__([JOB, NAME, "5.31g", "A1", "Send"])
        self.selected = {"Timelapse": "Off", "Auto Bed Leveling": "Auto", "Flow Dynamics Calibration": "Auto"}
        self.picker = ["AMS Slots", "A1", "A2"]
        self.disabled = False

    def options(self):
        for label, (x, y) in zip(self.selected, [(20, 475), (360, 475), (20, 520)]):
            yield label, ui.Word(label, x, y, x + 145, y + 16)
            for i, choice in enumerate(["Auto", "On", "Off"]):
                if label == "Timelapse" and choice == "Auto":
                    continue
                pos = x + 162 + i * 44
                yield label, ui.Word(choice, pos, y, pos + 22, y + 16)

    def picture(self, window):
        picture = super().picture(window)
        if window == SEND and not self.disabled:
            for label, word in self.options():
                if word.text == self.selected[label]:
                    ImageDraw.Draw(picture).rectangle([word.x0 + 1, word.y0 + 3, word.x1 - 1, word.y0 + 5], ui.GREEN)
        return picture

    def words(self, picture):
        if picture.width == PICKER.w:
            return [ui.Word(label, 10, 20 * i, 60, 20 * i + 12) for i, label in enumerate(self.picker)]
        return [*super().words(picture), *(w for _, w in self.options())]

    def click(self, window, x, y, *, deadline=None):
        super().click(window, x, y, deadline=deadline)
        if window == PICKER:
            assert y == 46
            self.lines[3] = "A2"
            self.open.remove(PICKER)
        elif y == 65:
            self.open.append(PICKER)
        elif y < 590:
            for label, word in self.options():
                if word.x0 < x < word.x1 and word.y0 < y < word.y1:
                    self.selected[label] = word.text
                    return
            pytest.fail("Clicked outside the option row")


SLOT_REQUEST = {**EXPECTED, "slots": ["A2"], "requested_slots": {1: "A2"}}
OPTIONS = {"bed_leveling": "on", "flow_calibration": "off", "timelapse": "on"}


def test_studio_can_apply_and_verify_settings_remotely(api, pair, quick, monkeypatch):
    pair.status["only_bambu_apps_may_control"] = True
    desk = SettingsDesk()

    def open_file(path):
        job = path.name.removesuffix(".gcode.3mf")
        desk.lines[0], desk.lines[2] = job, "3 g"
        desk.open = [replace(MAIN, title=job)]
        return "opened", ""

    monkeypatch.setattr(api, "_desk", lambda: desk)
    monkeypatch.setattr(api.slicer, "open_in_studio", open_file)
    card = api.start_print("Sample", ams_slots={"1": "A2"}, bed_leveling=True,
                           flow_calibration="off", timelapse=True)[-1]
    assert card["status"] == "waiting_for_yes" and not card["confirm_on_mac"], card
    assert card["print_options"] == OPTIONS
    assert desk.lines[3] == "A2"
    assert list(desk.selected.values()) == ["On", "On", "Off"]
    send = ("click", SEND.title, 632, 616)
    assert send not in desk.log
    reply = api.start_print("Sample", confirm=card["confirm"])[0]
    assert reply["status"] == "not_confirmed"
    assert "printer_status" in reply["next_step"] and "Do not repeat Send" in reply["next_step"]
    assert desk.log.count(send) == 1 and not pair.files and not pair.sent


@pytest.mark.parametrize("labels", [["Warning", "A1", "A2"], ["AMS Slots", "A2", "A2"],
                                    ["AMS Slots", "A3", "A4"], ["AMS Slots", "A2", "Cancel"]])
def test_unexpected_picker_never_selects_or_sends(quick, labels):
    desk = SettingsDesk()
    desk.picker = labels
    with pytest.raises(ui.Refused):
        ui.send(desk, JOB, SLOT_REQUEST)
    assert desk.log == ["print", ("click", SEND.title, 55, 65)]


def test_option_cannot_change_between_final_status_and_click(quick):
    desk = SettingsDesk()
    want = {**EXPECTED, "slots": ["A1"], "options": {"bed_leveling": "auto"},
            "before_send": lambda: desk.selected.update({"Auto Bed Leveling": "Off"})}
    with pytest.raises(ui.Refused, match="changed"):
        ui.send(desk, JOB, want)
    assert desk.log == ["print", "escape"]


def test_unreadable_active_options_never_clicked(quick):
    desk = SettingsDesk()
    desk.disabled = True
    with pytest.raises(ui.Refused, match="controls can't be verified"):
        ui.send(desk, JOB, {**EXPECTED, "slots": ["A1"], "options": OPTIONS})
    assert desk.log == ["print", "escape"]


def test_wrong_printer_prevents_any_setting_changes(quick):
    desk = SettingsDesk()
    desk.lines[1] = "Wrong printer"
    with pytest.raises(ui.Refused):
        ui.send(desk, JOB, {**SLOT_REQUEST, "options": OPTIONS})
    assert desk.log == ["print", "escape"]


def test_grouped_option_labels_use_vision_ranges():
    from types import SimpleNamespace
    from bambu_mcp.mac_desk import _option_words

    class Candidate:
        def __init__(self, boxes):
            self.boxes = boxes

        def boundingBoxForRange_error_(self, span, error):
            left, width = self.boxes[span]
            if left is None:
                return None, "unavailable"
            box = SimpleNamespace(origin=SimpleNamespace(x=left, y=0.6), size=SimpleNamespace(width=width, height=0.1))
            return SimpleNamespace(boundingBox=lambda: box), None

    line = ui.Word("Auto On Off", 10, 30, 160, 40)
    size = (200, 100)
    boxes = {(0, 4): (0.05, 0.2), (5, 2): (0.35, 0.1), (8, 3): (0.6, 0.2)}
    parsed = _option_words(Candidate(boxes), line, size)
    assert [(word.text, round(word.x0)) for word in parsed] == [("Auto", 10), ("On", 70), ("Off", 120)]
    for failure in [(None, None), (0.12, 0.1), (0.95, 0.1), (0.35, 0)]:
        assert _option_words(Candidate({**boxes, (5, 2): failure}), line, size) == [line]
    for other in [replace(line, confidence=0.45), replace(line, text="Send On Off"),
                  replace(line, text="AutoOn Off"), replace(line, text="On")]:
        assert _option_words(None, other, size) == [other]


@pytest.mark.parametrize("material", ["PLA-AERO", "TPU"])
def test_flow_override_refuses_unsupported_materials(api, pair, material, monkeypatch):
    summarize = api.slicer.summarize_sliced

    def with_material(path):
        result = summarize(path)
        result["plates"][0]["filaments"][0]["type"] = material
        return result

    monkeypatch.setattr(api.slicer, "summarize_sliced", with_material)
    pair.status["ams"][0]["trays"][1]["type"] = material
    for mode in ("auto", "on"):
        with pytest.raises(api.ToolError, match="Flow calibration"):
            api.start_print("Sample", ams_slots={"1": "A2"}, flow_calibration=mode)
    assert not pair.sent and not pair.files and not api._pending
    card = api.start_print("Sample", ams_slots={"1": "A2"}, flow_calibration="off")[-1]
    assert card["print_options"]["flow_calibration"] == "off"


def test_no_repeated_option_press_if_studio_ignores_it(quick):
    desk = SettingsDesk()
    desk.click = lambda *args: desk.log.append("ignored")
    with pytest.raises(ui.Refused, match="couldn't verify"):
        ui.send(desk, JOB, {**EXPECTED, "slots": ["A1"], "options": OPTIONS})
    assert desk.log == ["print", "ignored", "escape"]
