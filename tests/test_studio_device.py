"""Regular mode writes to simulated named controls only. No desktop or network."""
from types import SimpleNamespace

from PIL import Image
import pytest
from mcp.server.mcpserver.exceptions import ToolError

from bambu_mcp import studio_device as device, studio_ui as ui
from test_x2d7 import DEVICE, api, checked, printer


class Desktop:
    target = ui.Target(DEVICE.serial)
    main = ui.Window(1, "Studio", 0, 0, 800, 600, "main")

    def __init__(self, name, role, after, value="0"):
        self.ax = self
        self.props = {"main": {"AXChildren": ["target"]},
                      "target": {"AXRole": role, "AXTitle": name, "AXEnabled": True, "AXValue": value,
                                 "AXMinValue": 0, "AXMaxValue": 100}}
        self.other = []
        self.events = []
        self.lines = [DEVICE.serial, "Idle"]
        self.after = after

    def windows(self):
        return [self.main, *self.other]

    def _focused(self, w):
        return True

    def _front(self, w):
        assert w == self.main

    def _guard(self, w):
        assert self._focused(w) and self.windows() == [w]

    def _window_id(self, w, point):
        assert w == self.main and point == (155, 110)

    def _get(self, element, attr):
        return self.props[element].get(attr)

    def _box(self, element):
        return (100, 100, 110, 20)

    def picture(self, w):
        return Image.new("RGB", (800, 600))

    def words(self, image):
        return [ui.Word(line, 10, 10, 30, 30) for line in self.lines]

    def AXUIElementIsAttributeSettable(self, element, attr, pointer):
        return 0, True

    def AXUIElementSetAttributeValue(self, element, attr, value):
        self.events.append(value)
        self.props[element][attr] = value
        if self.props[element]["AXRole"] == "AXSlider":
            self.after()
        return 0

    def AXUIElementPerformAction(self, element, action):
        self.events.append(action)
        self.after()
        return 0


@pytest.fixture
def regular(api, printer, monkeypatch):
    printer.status.update(only_bambu_apps_may_control=True)
    printer.mode = "signed"

    def attach(*args):
        desk = Desktop(*args)
        monkeypatch.setattr(api, "_desk", lambda: desk)
        return desk

    return attach


@pytest.mark.parametrize("args,label,role,updated,events", [
    ({"bed_c": 55}, "Heatbed temperature", "AXTextField", {"bed_target_c": 55}, ["55", "AXConfirm"]),
    ({"chamber_c": 45}, "Chamber target temperature", "AXTextField", {"chamber_target_c": 45}, ["45", "AXConfirm"]),
    ({"left_auxiliary_percent": 18}, "Left aux fan", "AXSlider", {"fans_percent": {"left_auxiliary": 20}}, [20]),
    ({"airflow": "cooling"}, "Cooling mode", "AXButton", {"airflow": "cooling"}, ["AXPress"]),
    ({"speed": "silent"}, "Print speed Silent", "AXRadioButton", {"print_speed_level": "silent"}, ["AXPress"]),
])
def test_adjustments_require_live_feedback(api, regular, printer, args, label, role, updated, events):
    desk = regular(label, role, lambda: printer.status.update(updated))
    if "speed" in args:
        printer.status.update(state="RUNNING", job="Cube")
        desk.lines = [DEVICE.serial, "Cube", "Running"]
    assert api.adjust_printer(**args)["accepted"] == list(args)
    assert desk.events == events and not printer.sent


def test_regular_nozzle_requires_labeled_target(api, regular, printer):
    main = printer.status["nozzles"]["main"]
    desk = regular("Main nozzle temperature", "AXTextField", lambda: main.update(target_c=180))
    assert api.adjust_printer(main_nozzle_c=180)["accepted"]
    assert desk.events == ["180", "AXConfirm"] and not printer.sent


@pytest.mark.parametrize("issue", ["duplicate", "focus", "permission", "ambiguous", "offline", "wrong", "hidden",
                                     "bounds", "other", "mode", "new_job", "changed_spool", "target_changed", "conflict"])
def test_refuse_bad_controls(api, regular, printer, issue, monkeypatch):
    desk = regular("Bed temperature", "AXTextField", lambda: pytest.fail("unexpected action"))
    props = desk.props["target"]
    if issue == "duplicate":
        desk.props["main"]["AXChildren"].append("duplicate")
        desk.props["duplicate"] = props
    elif issue == "focus":
        desk._focused = lambda w: False
    elif issue == "ambiguous":
        props["AXTitle"] = "Set Temperature"
    elif issue == "conflict":
        props["AXDescription"] = "Main nozzle temperature"
    elif issue == "hidden":
        props["AXHidden"] = True
    elif issue == "offline":
        desk.lines.append("Disconnected")
    elif issue == "wrong":
        desk.lines[0] = "20POTHER"
    elif issue == "bounds":
        desk._box = lambda _: (-15, 0, 42, 90)
    elif issue == "other":
        desk.other.append(SimpleNamespace(title="Warning"))
    else:
        def later(*_):
            if issue == "new_job":
                printer.status.update(state="RUNNING", job="Cube")
            elif issue == "mode":
                printer.status.update(only_bambu_apps_may_control=False)
            elif issue == "changed_spool":
                printer.status["ams"][0]["trays"][0]["slot"] = "A2"
            elif issue == "target_changed":
                props["AXValue"] = "60"
            elif issue == "permission":
                api.CONFIG.write_text("{}")
            return printer.status
        reads = [True]
        monkeypatch.setattr(api, "_status", lambda: printer.status if reads and reads.pop() else later())
    assert "bed_c" in api.adjust_printer(bed_c=60)["failed"]
    assert not desk.events and not printer.sent


def test_ambiguous_after_adjustment_is_not_retried(api, regular, printer):
    desk = regular("Bed temperature", "AXTextField", lambda: None)
    result = api.adjust_printer(bed_c=55, chamber_c=50)
    assert result["accepted"] == [] and result["skipped"] == ["chamber_c"]
    assert "bed_c" in result["unconfirmed"] and desk.events == ["55", "AXConfirm"] and not printer.sent


@pytest.mark.parametrize("load", [True, False])
def test_regular_filament(api, regular, printer, load):
    main = printer.status["nozzles"]["main"]
    main.update(loaded_from=None if load else "AMS A1")
    printer.status["ams"][0]["trays"][0].update(nozzle_temp_range=[190, 220])
    desk = regular("Load A1 into main nozzle" if load else "Unload main nozzle", "AXButton",
                   lambda: main.update(loaded_from="AMS A1" if load else None))
    assert api.change_filament("main", "A1" if load else "")["accepted"]
    assert desk.events == ["AXPress"] and not printer.sent


def test_never_use_generic_load(api, regular, printer):
    printer.status["ams"][0]["trays"][0].update(nozzle_temp_range=[190, 220])
    desk = regular("Load", "AXButton", lambda: pytest.fail())
    with pytest.raises(ToolError, match="accessible control"):
        api.change_filament("main", "A1")
    assert not desk.events and not printer.sent


@pytest.mark.parametrize("after", [{"job": "Another"}, {"state": "RUNNING"}, {"missing_fields": ["hms"]},
                                    {"only_bambu_apps_may_control": False}])
def test_change_of_context_does_not_confirm_old_action(api, regular, printer, after):
    desk = regular("Bed temperature", "AXTextField", lambda: printer.status.update(bed_target_c=55, **after))
    result = api.adjust_printer(bed_c=55)
    assert "bed_c" in result["unconfirmed"] and desk.events == ["55", "AXConfirm"]


def test_text_field_replaced_before_confirm(api, regular, printer):
    desk = regular("Bed temperature", "AXTextField", lambda: pytest.fail())
    write = desk.AXUIElementSetAttributeValue

    def switch(*args):
        result = write(*args)
        desk.props["target"]["AXTitle"] = "Main nozzle temperature"
        return result

    desk.AXUIElementSetAttributeValue = switch
    result = api.adjust_printer(bed_c=55)
    assert "bed_c" in result["unconfirmed"] and desk.events == ["55"]


@pytest.mark.parametrize("label", ["Idle", "Printing", "Running", "Device", "Offline", "Paused"])
def test_status_label_cannot_be_a_studio_name(label):
    from bambu_mcp import connection
    with pytest.raises(connection.ConfigurationError):
        connection.studio_name({"printer": {"studio_name": label}})


def test_explicit_chamber_off_is_different_from_no_target(report):
    from bambu_mcp import printer as prn
    data = report()
    assert device.observed(prn.summarize(data), "chamber_c", 0)
    del data["print"]["device"]["ctc"]["info"]["temp"]
    assert not device.observed(prn.summarize(data), "chamber_c", 0)


@pytest.mark.parametrize("value", [None, False, -1, "invalid", 255])
def test_missing_fan_state_cannot_confirm_off(report, value):
    from bambu_mcp import printer as prn
    data = report()
    data["print"]["device"]["airduct"]["parts"] = [{"id": 16, "state": value}]
    assert not device.observed(prn.summarize(data), "part_cooling_percent", 0)


def test_invalid_source_does_not_confirm_unload(report):
    from bambu_mcp import printer as prn
    data = report()
    for source in (0xFFFF, 0xFEFF, 0x1234):
        data["print"]["device"]["extruder"]["info"][0]["snow"] = source
        assert bool(prn.summarize(data)["missing_fields"]) == (source == 0x1234)
