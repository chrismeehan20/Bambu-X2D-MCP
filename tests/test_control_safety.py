"""Simulated control, including changes after a review and during an upload. No printer, GUI or dialogs."""
import dataclasses
import ftplib
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from bambu_mcp import confirm, control, studio_ui
from test_x2d7 import DEVICE, Desk, Printer, offer, printer, quick
from test_x2d_regressions import api, checked, idle_status
from test_x2d_studio_regressions import create, studio


def configure(api, **values):
    api.CONFIG.write_text(json.dumps({**json.loads(api.CONFIG.read_text()), **values}))


@pytest.mark.parametrize("mode", [None, "", 0, "false"])
def test_missing_or_invalid_mode_cannot_authorize_direct_commands(api, printer, mode):
    printer.status["only_bambu_apps_may_control"] = mode
    with pytest.raises(ToolError, match="control mode"):
        api.start_print("Sample")
    with pytest.raises(ToolError, match="Developer Mode"):
        api.adjust_printer(bed_c=60)
    with pytest.raises(ToolError, match="Developer Mode"):
        api.change_filament("main", "A1")
    assert not printer.files and not printer.sent


@pytest.mark.parametrize("flag", [None, "true", 1])
def test_drive_must_be_present(api, printer, flag):
    printer.status["usb_drive"] = flag
    with pytest.raises(ToolError, match="USB drive"):
        api.start_print("Sample")


@pytest.mark.parametrize("change", ["spool_id", "color", "stock", "mode", "usb", "serial", "pin", "epoch", "notes", "offline"])
def test_offer_bound_to_printer_and_contents_not_just_slot(api, printer, monkeypatch, change):
    spool = printer.status["ams"][0]["trays"][0]
    spool["spool_id"] = "first"
    code = offer(api)[-1]["confirm"]
    if change == "spool_id":
        spool["spool_id"] = "second"
    elif change == "color":
        spool["color"] = "#FFFFFE"
    elif change == "stock":
        spool["remaining_grams"] = None
    elif change == "mode":
        printer.status["only_bambu_apps_may_control"] = True
    elif change == "usb":
        printer.status["usb_drive"] = None
    elif change == "epoch":
        configure(api, control_epoch="changed")
    elif change == "notes":
        printer.status["front_door_open"] = True
    elif change == "offline":
        monkeypatch.setattr(api, "_status", lambda: (_ for _ in ()).throw(TimeoutError("Printer offline")))
    else:
        other = dataclasses.replace(DEVICE, **({"serial": "20POTHER"} if change == "serial" else {"mqtt_sha256": "b" * 64}))
        configure(api, printer={"paired_serial": other.serial, "mqtt_sha256": other.mqtt_sha256})
        monkeypatch.setattr(api, "_printer_conn", lambda: other)
    with pytest.raises(ToolError, match="changed|USB drive|offline"):
        api.start_print("Sample", confirm=code)
    assert not printer.files and not printer.sent and code not in api._pending


@pytest.mark.parametrize("change", ["mode", "busy", "drive", "spool", "permission", "project", "expired", "copy"])
def test_last_check_after_the_upload(api, printer, monkeypatch, change):
    code = offer(api)[-1]["confirm"]
    end = api._pending[code]["until"]

    def upload(device, path, name):
        printer.upload(device, path, name)
        if change == "mode":
            printer.status["only_bambu_apps_may_control"] = True
        elif change == "busy":
            printer.status["state"] = "RUNNING"
        elif change == "drive":
            printer.status["usb_drive"] = False
        elif change == "spool":
            printer.status["ams"][0]["trays"][0]["color"] = "#010203"
        elif change == "permission":
            configure(api, allow_control=False)
        elif change == "expired":
            monkeypatch.setattr(api.time, "monotonic", lambda: end + 1)
        elif change == "copy":
            path.write_bytes(b"changed")
        else:
            api.ws.invalidate(api.WORKSPACE / "Sample")

    monkeypatch.setattr(control, "upload", upload)
    with pytest.raises(ToolError):
        api.start_print("Sample", confirm=code)
    assert printer.files and not printer.sent


def test_local_approval_cannot_be_supplied_by_the_chat(api, printer, monkeypatch):
    configure(api, confirm_print_on_mac=True)
    seen = []
    monkeypatch.setattr(api.confirm, "before_print", lambda **params: seen.append(params))
    card = offer(api)[-1]
    assert not seen and card["confirm_on_mac"] is True
    with pytest.raises(ToolError, match="declined"):
        api.start_print("Sample", confirm=card["confirm"])
    assert seen[0]["serial"] == DEVICE.serial and seen[0]["job"] == card["job"]
    assert not printer.sent and not printer.files


def test_malformed_setting_cannot_disable_a_local_check(api, printer, monkeypatch):
    configure(api, allow_gui=False, confirm_print_on_mac=0)
    monkeypatch.setattr(api.confirm, "before_print", lambda **_: pytest.fail("unexpected dialog"))
    with pytest.raises(ToolError, match="allow_gui"):
        api.start_print("Sample")
    configure(api, confirm_print_on_mac=False)
    card = offer(api)[-1]
    assert not card["confirm_on_mac"]
    assert api.start_print("Sample", confirm=card["confirm"])[0]["status"] == "started"


@pytest.mark.parametrize("answer, ok", [("allowed", True), ("declined", False), ("no answer", False), (None, False)])
def test_dialog_requires_explicit_print(monkeypatch, answer, ok):
    def respond(args, **kw):
        assert args[0] == "/usr/bin/osascript"
        assert 'buttons {"Cancel", "Print"}' in kw["input"] and "default button 1" in kw["input"]
        assert "my-job" in args[2] and "my-job" not in kw["input"]
        if answer is None:
            raise subprocess.TimeoutExpired("test", 1)
        return SimpleNamespace(returncode=0, stdout=answer)
    monkeypatch.setattr(subprocess, "run", respond)
    monkeypatch.setattr(sys, "platform", "darwin")
    assert confirm.before_print(job="my-job", serial=DEVICE.serial, plate=1, bed="hot_plate",
                                filaments=[], way="Studio") is ok


def test_uncertain_dispatch_survives_another_client(api, printer):
    printer.mode = "dead"
    card = offer(api)[-1]
    assert api.start_print("Sample", confirm=card["confirm"])[0]["status"] == "not_confirmed"
    api._pending.clear()
    with pytest.raises(ToolError, match="earlier start"):
        api.start_print("Sample")
    assert printer.commands() == ["project_file"]


def test_other_confirmations_invalid_even_after_finish(api, printer):
    first = offer(api)[-1]["confirm"]
    stale = api._pending[first]
    card = offer(api)[-1]
    api._pending[first] = stale  # a second client still holds this
    api.start_print("Sample", confirm=card["confirm"])
    printer.status.update(state="IDLE", job=None)
    with pytest.raises(ToolError, match="Another print"):
        api.start_print("Sample", confirm=first)
    assert printer.commands() == ["project_file"]


def test_full_job_identity_not_incidental_code(api, printer, monkeypatch):
    code = offer(api)[-1]["confirm"]
    monkeypatch.setattr(control, "send", lambda *a, **kw: printer.status.update(state="RUNNING", job=f"{code}-Other"))
    assert api.start_print("Sample", confirm=code)[0]["status"] == "sent"


def test_print_name_is_portable_for_every_project(api, printer):
    project = "Gear set 倉庫 🛠"
    (api.WORKSPACE / "Sample").rename(api.WORKSPACE / api._safe_name(project))
    card = api.start_print(project)[-1]
    api.start_print(project, confirm=card["confirm"])
    assert re.fullmatch(r"[A-Za-z0-9._-]{1,100}\.gcode\.3mf", printer.sent[0]["file"])


def studio_offer(api, printer, monkeypatch):
    printer.status.update(only_bambu_apps_may_control=True)
    desk = Desk()
    opened = []

    def open_file(path):
        job = path.name.removesuffix(".gcode.3mf")
        desk.lines = [job, "3 g", "A1", "Send"]
        desk.open = [studio_ui.Window(7, job, 0, 0, 1200, 800)]
        opened.append(path)
        return "opened", ""

    monkeypatch.setattr(api, "_desk", lambda: desk)
    monkeypatch.setattr(api.slicer, "open_in_studio", open_file)
    card = offer(api)[-1]
    return desk, opened[0], card["confirm"]


def test_studio_requires_same_review_copy(api, printer, quick, monkeypatch):
    desk, path, code = studio_offer(api, printer, monkeypatch)
    path.write_bytes(b"another slice")
    with pytest.raises(ToolError, match="review file changed"):
        api.start_print("Sample", confirm=code)
    assert not [x for x in desk.log if isinstance(x, tuple)] and not printer.sent


@pytest.mark.parametrize("changed_during", ["review", "send"])
def test_studio_rechecks_staged_copy_before_offer_and_dispatch(api, printer, quick, monkeypatch, tmp_path, changed_during):
    from bambu_mcp import mac_desk, studio_session

    staged = tmp_path / "staged.gcode.3mf"
    checks, dialogs = [], []
    keys = Desk.keys

    def open_dialog(desk, window, name):
        keys(desk, window, name)
        if name == "print":
            dialogs.append(desk)
            if len(dialogs) == (1 if changed_during == "review" else 2):
                staged.write_bytes(b"changed while Studio had the dialog open")

    def verify(source, pid, digest, *, inspect=False):
        if not checks:
            shutil.copyfile(source, staged)
        assert api.ws.slice_digest(source) == digest
        checks.append((pid, inspect, len(dialogs)))
        if api.ws.slice_digest(staged) != digest:
            raise control.ControlError("staged preview changed")
        return 7

    monkeypatch.setattr(Desk, "keys", open_dialog)
    monkeypatch.setattr(Desk, "verify_preview", mac_desk.MacDesk.verify_preview, raising=False)
    monkeypatch.setattr(studio_session, "verify_copy", verify)
    monkeypatch.setattr(api.print_guard.Dispatch, "begin", lambda *_: pytest.fail("dispatch armed before validation"))
    with pytest.raises(ToolError, match="staged preview changed"):
        _, _, code = studio_offer(api, printer, monkeypatch)
        assert changed_during == "send"
        api.start_print("Sample", confirm=code)
    expected = [(None, True, 0), (7, False, 1)]
    if changed_during == "send":
        expected.extend([(7, True, 1), (7, False, 2)])
    assert checks == expected and not api._pending
    assert not any(isinstance(item, tuple) for desk in dialogs for item in desk.log)
    assert not printer.files and not printer.sent


def test_studio_question_after_send_is_uncertain(api, printer, quick, monkeypatch):
    desk, _, code = studio_offer(api, printer, monkeypatch)
    desk.after_click = [studio_ui.Window(7, "Warning", 0, 0, 300, 200)]
    reply = api.start_print("Sample", confirm=code)[-1]
    assert reply["status"] == "not_confirmed" and "Warning" in reply["problem"]
    assert len([x for x in desk.log if isinstance(x, tuple)]) == 1 and not printer.sent


def test_studio_cannot_send_multiple_plates(api, printer, monkeypatch):
    printer.status["only_bambu_apps_may_control"] = True
    monkeypatch.setattr(api.slicer, "sliced_plates", lambda *_: [1, 2])
    with pytest.raises(ToolError, match="single-plate"):
        api.start_print("Sample")
    assert not printer.sent


def test_regular_mode_does_not_fall_back_on_studio_failure(api, printer):
    printer.status.update(only_bambu_apps_may_control=True, state="RUNNING")
    result = api.control_print("pause")
    assert not result["confirmed"] and not printer.sent


def test_replacement_job_does_not_confirm_resume(api, printer, monkeypatch):
    printer.status.update(state="PAUSE", job="one")
    monkeypatch.setattr(control, "send", lambda *a, **kw: printer.status.update(state="RUNNING", job="two"))
    assert not api.control_print("resume")["confirmed"]


@pytest.mark.parametrize("regular", [True, False])
@pytest.mark.parametrize("second", [True, False])
def test_light_addresses_only_the_reported_chamber_strips(api, printer, report, regular, second):
    from bambu_mcp import printer as prn
    raw = report()
    # The standard X2D fixture also has a work_light. It is not a second chamber strip.
    if second:
        raw["print"]["lights_report"].append({"node": "chamber_light2", "mode": "off"})
    printer.status.update(prn.summarize(raw), only_bambu_apps_may_control=regular)
    assert api.adjust_printer(light="on")["accepted"] == ["light"]
    expected = ["chamber_light", "chamber_light2"] if second else ["chamber_light"]
    assert [cmd["led_node"] for cmd in printer.sent] == expected
    assert all(cmd["led_mode"] == "on" for cmd in printer.sent)


def test_light_does_not_ignore_main_strip_failure(api, printer, monkeypatch):
    def send(device, kind, body):
        assert body["led_node"] == "chamber_light"
        raise control.ControlError("did not find the valid led: chamber_light")
    monkeypatch.setattr(control, "send", send)
    result = api.adjust_printer(light="off")
    assert not result["accepted"] and "chamber_light" in result["failed"]["light"]


def test_adjustment_reports_partial_changes_and_stops_batch(api, printer, monkeypatch):
    printer.status.update(chamber_light="off", chamber_light2="off")
    calls = []
    def send(device, kind, body):
        calls.append(body)
        if len(calls) == 2:
            raise control.Unconfirmed("no answer")
    monkeypatch.setattr(control, "send", send)
    result = api.adjust_printer(light="on", bed_c=50)
    assert len(calls) == 2 and "light" in result["unconfirmed"] and result["skipped"] == ["bed_c"]
    assert "Nothing was changed" not in result["next_step"]


@pytest.mark.parametrize("n", [-2, -4, "-2", "-4"])
def test_filament_refusals_are_not_success(n):
    with pytest.raises(control.ControlError, match="too hot"):
        control._verdict({"command": "ams_change_filament", "errno": n})


@pytest.mark.parametrize("answer", [{"err_code": "84033543"}, {"errno": True}, {"errno": 1}, {"err_code": "13"},
                                     {"result": None}, {"result": "pending"}, {"err_code": ""}, {}])
def test_no_success_on_an_ambiguous_or_failed_reply(answer):
    with pytest.raises(control.ControlError):
        control._verdict(answer)


def test_size_uses_binary_mode(monkeypatch):
    calls = []
    monkeypatch.setattr(ftplib.FTP, "size", lambda self, name: calls.append(name))
    server = control._FileServer.__new__(control._FileServer)
    server.voidcmd = calls.append
    server.size("job")
    assert calls == ["TYPE I", "job"]


def test_lost_source_cannot_turn_stale_export_into_foreign_file(api, checked, tmp_path):
    path, _ = checked
    export = tmp_path / "a.gcode.3mf"
    shutil.copyfile(path, export)
    (api.WORKSPACE / "Sample" / "project.3mf").unlink()
    assert api.inspect_sliced_file(str(export))["check"]["status"] == "blocked"
    for operation in (api.preview_sliced_file, api.open_sliced_file):
        with pytest.raises(ToolError, match="stale"):
            operation(str(export))


def test_real_studio_slice_to_simulated_developer_print(studio, models, monkeypatch):
    """Use the real plate.json, project settings, preflight and toolpath. Simulate everything beyond the computer."""
    create(studio, models, n=1)
    result = studio.slice("Check")
    status = idle_status()
    status.update(usb_drive=True, job=None)
    status["ams"][0]["trays"][0].update(color="#000000", remaining_grams=900)
    fake = Printer(status)
    studio.CONFIG.write_text(json.dumps({"allow_control": True, "printer": {
        "paired_serial": DEVICE.serial, "mqtt_sha256": DEVICE.mqtt_sha256}}))
    monkeypatch.setattr(studio, "_printer_conn", lambda: DEVICE)
    monkeypatch.setattr(studio, "_status", lambda: status)
    monkeypatch.setattr(studio.confirm, "before_print", lambda **_: True)
    monkeypatch.setattr(studio.connection, "camera", lambda *_: b"picture")
    monkeypatch.setattr(control, "upload", fake.upload)
    monkeypatch.setattr(control, "send", fake.send)
    card = studio.start_print("Check")[-1]
    assert card["status"] == "waiting_for_yes", card
    assert studio.start_print("Check", confirm=card["confirm"])[0]["status"] == "started"
    assert fake.sent[0]["bed_type"] == "textured_plate" and fake.sent[0]["ams_mapping"] == [0]
    assert list(fake.files.values()) == [Path(result["file"]).read_bytes()]


@pytest.mark.parametrize("temp", [None, 65535, -1, float("nan")])
def test_unreadable_temperature_cannot_start_filament_change(api, printer, temp):
    printer.status["nozzles"]["main"].update(temp_c=temp, loaded_from="AMS A1")
    with pytest.raises(ToolError, match="nozzle temperature"):
        api.change_filament("main")
    assert not printer.sent


def test_loaded_filament_limits_incoming_filament_temperature(api, printer):
    printer.status["nozzles"]["main"]["loaded_from"] = "AMS A1"
    trays = printer.status["ams"][0]["trays"]
    trays[0]["nozzle_temp_range"] = [180, 220]
    trays.append({**trays[0], "slot": "A2", "nozzle_temp_range": [240, 260]})
    with pytest.raises(ToolError, match="Unload"):
        api.change_filament("main", "A2")
    assert not printer.sent


@pytest.mark.parametrize("case", ["subscription", "refused", "publish", "ok", "no reply", "bad reply"])
def test_mqtt_controls_publish_at_most_once(monkeypatch, case):
    sent = []

    class Client:
        def __init__(self, *a, **kw):
            assert kw["reconnect_on_failure"] is False

        def tls_set_context(self, ctx): pass
        def username_pw_set(self, name, code): pass
        def connect(self, *a, **kw): pass
        def disconnect(self): pass
        def loop_stop(self): pass

        def loop_start(self):
            self.on_connect(self, None, None, 0)
            if case != "subscription":
                for _ in range(2):
                    self.on_subscribe(self, None, 1, [128 if case == "refused" else 1])

        def subscribe(self, topic, qos):
            self.topic = topic
            return (1 if case == "subscription" else 0), 1

        def publish(self, topic, payload, qos):
            sent.append(payload)
            command = json.loads(payload)["print"]
            if case in ("ok", "bad reply"):
                response = {**command, "result": "success" if case == "ok" else "fail"}
                self.on_message(self, None, SimpleNamespace(topic=self.topic, retain=False,
                                                             payload=json.dumps({"print": response})))
            return SimpleNamespace(rc=int(case == "publish"))

    monkeypatch.setattr(control.mqtt, "Client", Client)
    args = (DEVICE, "print", {"command": "pause"})
    if case == "ok":
        assert control.send(*args, timeout=0.01)["result"] == "success"
    else:
        error = control.Unconfirmed if case in ("publish", "no reply") else control.ControlError
        with pytest.raises(error):
            control.send(*args, timeout=0.01)
    assert len(sent) == (0 if case in ("subscription", "refused") else 1)


def test_pause_cannot_precede_first_layer(api, checked, monkeypatch):
    project = api._load("Sample")
    project.settings.update(initial_layer_print_height="0.2", layer_height="0.2")
    monkeypatch.setattr(api, "_load", lambda _: project)
    with pytest.raises(ToolError, match="first layer"):
        api.set_layer_pauses("Sample", when_mm_tall=[0.198])


@pytest.mark.parametrize("heater", ["bed", "chamber", "nozzle"])
def test_toolpath_checked_against_control_limits(api, printer, checked, heater):
    path, _ = checked
    plate = api.slicer.summarize_sliced(path)["plates"][0]
    plate["toolpath"][heater + "_max_c"] = control.LIMITS[heater] + 1
    result = api._compare_with_printer(plate)
    assert not result["ready"] and any("connector limit" in p for p in result["problems"])


@pytest.mark.parametrize("delay", [0, 1])
def test_preflight_rechecks_dark_frame_and_keeps_job_authorization_separate(api, printer, monkeypatch, delay):
    import io
    from PIL import Image
    import numpy as np
    from bambu_mcp import bed_review
    def jpeg(pixels):
        stream = io.BytesIO()
        Image.fromarray(pixels).save(stream, format="JPEG")
        return stream.getvalue()
    bright = jpeg(np.random.default_rng(42).integers(70, 145, (360, 640), dtype=np.uint8))
    images = iter([jpeg(np.zeros((360, 640), dtype=np.uint8)), bright])
    monkeypatch.setattr(api.connection, "camera", lambda *_: next(images))
    monkeypatch.setattr(bed_review.time, "sleep", lambda *_: None)
    printer.status["chamber_light"] = "off"
    called = []
    original = api._live
    reads = []

    def delayed_report(binding):
        status = original(binding)
        if called:
            reads.append(True)
            if len(reads) <= delay:
                return {**status, "chamber_light": "off"}
        return status

    monkeypatch.setattr(api, "_live", delayed_report)

    def illuminate(device, on, second=False):
        called.append((on, second))
        printer.status["chamber_light"] = "on"
    monkeypatch.setattr(control, "light", illuminate)
    frame, review = offer(api)
    assert frame.data == bright and called == [(True, False)]
    assert len(reads) > delay
    assert review["bed_review"]["visibility"] == "reviewable"
    assert review["bed_review"]["lamp"] == "turned_on"
    assert "Inspect the live camera frame" in review["next_step"]
    assert "clear yes in the chat" in review["next_step"]
    assert not printer.files and not printer.sent
