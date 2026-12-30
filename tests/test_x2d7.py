"""Controlling the printer: who may, what is asked first, what is sent, and what is claimed afterwards.

No printer and no Studio window is involved. The printer's side of the connection is a small stand-in, and so is the desk."""
import ftplib
import io
import json
import zipfile
from types import SimpleNamespace

import pytest
from mcp.server.mcpserver.exceptions import ToolError
from PIL import Image, ImageDraw

from bambu_mcp import connection as conn
from bambu_mcp import control, studio_ui
from test_connection import config, modify
from test_x2d_regressions import api, checked, idle_status, make_project, record_slice

DEVICE = conn.Device("192.0.2.1", "20PTEST", "dummy-value", "a" * 64, "", False)


# ------------------------------------------------------------------ the switch
@pytest.fixture
def terminal(monkeypatch):
    monkeypatch.setattr(conn, "at_terminal", lambda: True)
    return lambda answer: monkeypatch.setattr("builtins.input", lambda *_: answer)


@pytest.mark.parametrize("value, allowed", [(True, True), (False, False), ("true", False), (1, False), (None, False)])
def test_only_a_plain_true_allows_control(value, allowed):
    assert conn.may_control({"allow_control": value}) is allowed
    assert conn.may_control({}) is False


def test_control_can_only_be_turned_on_by_a_person(config, terminal, monkeypatch):
    terminal("n")
    conn.set_control(config, True)
    assert "allow_control" not in json.loads(config.read_text())
    conn.set_control(config, True, remember_no=True)  # during setup, so that it isn't asked every time
    assert json.loads(config.read_text())["allow_control"] is False
    terminal("y")
    before = json.loads(config.read_text())
    conn.set_control(config, True)
    assert json.loads(config.read_text()) == {**before, "allow_control": True}
    conn.set_control(config, False)
    assert json.loads(config.read_text())["allow_control"] is False
    monkeypatch.setattr(conn, "at_terminal", lambda: False)
    with pytest.raises(conn.ConfigurationError, match="person at a terminal"):
        conn.set_control(config, True)
    assert json.loads(config.read_text())["allow_control"] is False


@pytest.mark.parametrize("call", [
    lambda s: s.start_print("Sample"), lambda s: s.start_print("Sample", confirm="ABCDEF"), lambda s: s.control_print("stop"),
    lambda s: s.adjust_printer(light="off"), lambda s: s.change_filament("main", "A1")])
def test_everything_is_refused_while_control_is_off(api, checked, monkeypatch, call):
    monkeypatch.setattr(control, "send", lambda *_a, **_k: pytest.fail("sent"))
    monkeypatch.setattr(control, "upload", lambda *_a, **_k: pytest.fail("uploaded"))
    with pytest.raises(ToolError, match="--control on"):
        call(api)


def test_setup_asks_once(config, monkeypatch, capsys):
    from bambu_mcp import setup_cli
    asked = []
    monkeypatch.setattr(conn, "at_terminal", lambda: True)
    monkeypatch.setattr(conn, "_yes", lambda q: bool(asked.append(q)))
    monkeypatch.setattr(setup_cli, "add_to_claude_app", lambda *_: True)
    monkeypatch.setattr(setup_cli, "add_to_cli", lambda *_: True)
    monkeypatch.setattr(setup_cli, "let_codex_wait", lambda *a, **kw: None)
    monkeypatch.setattr(setup_cli, "_ask", lambda *_: pytest.fail("unexpected setup question"))
    for _ in range(2):
        setup_cli.run(config, lambda _: {"checks": [], "overall": "ok"})
    assert len(asked) == 1 and json.loads(config.read_text())["allow_control"] is False
    assert conn.version() in capsys.readouterr().out and conn.version().count(".") >= 2


CODEX = """model = "x"  # mine

[mcp_servers.other]
command = "a"

[mcp_servers.bambu-x2d]
command = "/x/python"
args = ["/x/run_server.py"]

[mcp_servers.bambu-x2d.env]
A = "1"
"""


@pytest.mark.parametrize("text, answer, changed", [
    (CODEX, True, True), (CODEX, False, False), (CODEX.replace("args", "tool_timeout_sec = 99\nargs"), True, False),
    (CODEX.replace("[mcp_servers.bambu-x2d]", '[mcp_servers."bambu-x2d"]'), True, False), ("model = 3", True, False), ("[broken", True, False)])
def test_codex_gets_time_to_slice_and_keeps_the_rest(tmp_path, monkeypatch, text, answer, changed):
    from bambu_mcp import setup_cli
    path = tmp_path / "config.toml"
    path.write_text(text)
    monkeypatch.setattr(setup_cli, "_ask", lambda *_: answer)
    setup_cli.let_codex_wait(path)
    header = "[mcp_servers.bambu-x2d]\n"
    assert path.read_text() == (text.replace(header, header + "tool_timeout_sec = 900\n") if changed else text)
    assert [p.read_text() for p in tmp_path.glob("*.backup-*")] == ([text] if changed else [])
    setup_cli.let_codex_wait(tmp_path / "missing.toml")


# ------------------------------------------------------------------ a printer that does what it's told
class Printer:
    """Takes commands like an X2D. `mode`: developer, signed (only Bambu's apps), silent (acts, but never answers), dead."""

    def __init__(self, status, mode="developer"):
        self.status, self.mode, self.sent, self.files = status, mode, [], {}
        status["only_bambu_apps_may_control"] = mode == "signed"

    def send(self, device, kind, body, timeout=10.0):
        self.sent.append(body)
        if self.mode == "signed" and kind == "print":
            control._verdict({"result": "failed", "reason": "mqtt message verify failed", "err_code": 84033543})
        if self.mode != "dead":
            state = {"pause": "PAUSE", "resume": "RUNNING", "stop": "FAILED", "project_file": "PREPARE"}.get(body["command"])
            if state:
                self.status["state"] = state
            if body["command"] == "project_file":
                self.status["job"] = body["subtask_name"]
        if self.mode in ("silent", "dead"):
            raise control.Unconfirmed("The printer didn't answer.")
        return {"result": "success"}

    def upload(self, device, path, name):
        self.files[name] = path.read_bytes()

    def commands(self):
        return [b["command"] for b in self.sent]


@pytest.fixture
def printer(api, checked, monkeypatch):
    path, status = checked
    with zipfile.ZipFile(path) as z:
        names = z.namelist()
    if "Metadata/plate_1.json" not in names:
        monkeypatch.setattr(control, "plate_type", lambda *_: "textured_plate")
        # This synthetic two-member fixture has no model, plate configuration or checksum.
        # Exercise the two distinct file hashes without invoking the real Studio package conversion.
        def mock_preview(source, target):
            target.write_bytes(source.read_bytes() + b"mock preview")
        monkeypatch.setattr(api.studio_slice, "write_preview", mock_preview)
    api.CONFIG.write_text(json.dumps({**json.loads(api.CONFIG.read_text()), "allow_control": True,
                                     "printer": {"paired_serial": DEVICE.serial, "mqtt_sha256": DEVICE.mqtt_sha256}}))
    for nozzle in status["nozzles"].values():
        nozzle.setdefault("temp_c", 25)
    monkeypatch.setattr(api.confirm, "before_print", lambda **_: True)  # never open a real dialog
    fake = Printer(status)
    status.update(usb_drive=True, job=None)
    monkeypatch.setattr(control, "send", fake.send)
    monkeypatch.setattr(control, "upload", fake.upload)
    monkeypatch.setattr(control.time, "sleep", lambda _: None)
    monkeypatch.setattr(control, "wait_for", lambda read, done, *_: next(((True, s) for _ in range(3) if done(s := read())), (False, read())))
    monkeypatch.setattr(api, "_printer_conn", lambda *_: DEVICE)
    frame = io.BytesIO()
    Image.new("RGB", (640, 360), (150, 150, 150)).save(frame, format="JPEG")
    monkeypatch.setattr(api.connection, "camera", lambda *_: frame.getvalue())
    monkeypatch.setattr(api, "_desk", lambda: (_ for _ in ()).throw(control.ControlError("Studio can't be used here.")))
    api._pending.clear()
    return fake


def offer(api):
    out = api.start_print("Sample")
    assert out[-1]["status"] == "waiting_for_yes", out
    return out


# ------------------------------------------------------------------ starting
def test_a_print_starts_only_with_the_second_call(api, printer):
    out = offer(api)
    assert len(out) == 2 and out[0].data == api.connection.camera(api.CONFIG)
    assert not printer.sent and not printer.files
    code = out[-1]["confirm"]
    done = api.start_print("Sample", confirm=code.lower())
    assert done[0]["status"] == "started" and code in done[0]["job"]
    assert printer.commands() == ["project_file"]
    body = printer.sent[0]
    assert list(printer.files) == [body["file"]] and body["url"] == "file:///media/usb0/" + body["file"]
    assert body["ams_mapping"] == [0] and body["ams_mapping2"] == [{"ams_id": 0, "slot_id": 0}] and body["use_ams"] is True
    with pytest.raises(ToolError, match="unknown, used"):
        api.start_print("Sample", confirm=code)
    assert printer.commands() == ["project_file"]


def test_made_up_old_and_foreign_codes_start_nothing(api, printer, monkeypatch):
    code = offer(api)[-1]["confirm"]
    with pytest.raises(ToolError, match="unknown"):
        api.start_print("Sample", confirm="ZZZZZZ")
    newer = offer(api)[-1]["confirm"]
    with pytest.raises(ToolError, match="unknown"):  # a new offer replaces the old one
        api.start_print("Sample", confirm=code)
    with pytest.raises(ToolError, match="unknown"):
        api.start_print("Sample", plate=2, confirm=newer)
    last = offer(api)[-1]["confirm"]
    now = api.time.monotonic()
    monkeypatch.setattr(api.time, "monotonic", lambda: now + api.CONFIRM_SECONDS + 1)
    with pytest.raises(ToolError, match="ten minutes"):
        api.start_print("Sample", confirm=last)
    assert not printer.sent


@pytest.mark.parametrize("change", ["busy", "spool gone", "another spool", "printer error"])
def test_a_change_after_the_yes_stops_it(api, printer, change):
    code = offer(api)[-1]["confirm"]
    trays = printer.status["ams"][0]["trays"]
    if change == "busy":
        printer.status["state"] = "RUNNING"
    elif change == "spool gone":
        trays.clear()
    elif change == "another spool":
        trays[0]["slot"] = "A2"
    else:
        printer.status["errors"] = {"print_error": {"code": "0300-8008"}, "hms": []}
    with pytest.raises(ToolError, match="changed since"):
        api.start_print("Sample", confirm=code)
    assert not printer.sent and not printer.files


def test_a_new_slice_needs_a_new_yes(api, printer):
    code = offer(api)[-1]["confirm"]
    api._pending[code]["sha256"] = "0" * 64
    with pytest.raises(ToolError, match="changed since"):
        api.start_print("Sample", confirm=code)
    assert not printer.sent


def test_a_job_that_isnt_ready_gets_no_code(api, printer):
    printer.status["ams"][0]["trays"][0]["remaining_grams"] = 1
    out = api.start_print("Sample")
    assert out[0]["status"] == "not_ready" and "confirm" not in out[0] and not api._pending


def test_without_a_usb_drive_nothing_is_offered(api, printer):
    printer.status["usb_drive"] = False
    with pytest.raises(ToolError, match="USB drive"):
        api.start_print("Sample")
    assert not api._pending


def test_without_a_camera_the_user_is_told_to_look(api, printer, monkeypatch):
    monkeypatch.setattr(api.connection, "camera", lambda *_: (_ for _ in ()).throw(RuntimeError("Liveview is off")))
    out = offer(api)
    assert len(out) == 1 and "Ask the user to look at the plate" in out[0]["next_step"]


def test_an_unanswered_start_is_checked_and_never_repeated(api, printer):
    printer.mode = "silent"
    assert api.start_print("Sample", confirm=offer(api)[-1]["confirm"])[0]["status"] == "started"
    printer.status.update(state="IDLE", job=None)
    printer.mode, printer.sent = "dead", []
    out = api.start_print("Sample", confirm=offer(api)[-1]["confirm"])
    assert out[0]["status"] == "not_confirmed" and "start twice" in out[0]["next_step"]
    assert printer.commands() == ["project_file"]


def test_a_job_that_is_still_on_its_way_isnt_called_started(api, printer, monkeypatch):
    code = offer(api)[-1]["confirm"]
    monkeypatch.setattr(control, "send", lambda *_a, **_k: {"result": "success"})
    out = api.start_print("Sample", confirm=code)[0]
    assert out["status"] == "sent" and code in out["sent_as"] and "printer_status" in out["next_step"]


def test_another_job_doesnt_count_as_ours(api, printer, monkeypatch):
    printer.mode = "dead"
    code = offer(api)[-1]["confirm"]
    normal = printer.send

    def someone_else(*a, **k):
        printer.status.update(state="RUNNING", job="Benchy")
        return normal(*a, **k)

    monkeypatch.setattr(control, "send", someone_else)
    assert api.start_print("Sample", confirm=code)[0]["status"] == "not_confirmed"


def test_the_last_print_being_stopped_doesnt_block_the_next(api, printer):
    printer.status["state"] = "FAILED"
    assert any("stopped or failed" in n for n in offer(api)[-1]["notes"])


# ------------------------------------------------------------------ pause, resume, stop
@pytest.mark.parametrize("action, before, after", [("pause", "RUNNING", "PAUSE"), ("resume", "PAUSE", "RUNNING"),
                                                   ("stop", "RUNNING", "FAILED"), ("stop", "PAUSE", "FAILED"),
                                                   ("stop", "PREPARE", "FAILED"), ("stop", "UNKNOWN", "FAILED")])
def test_a_job_is_controlled_and_confirmed(api, printer, action, before, after):
    printer.status["state"] = before
    out = api.control_print(action)
    assert out["confirmed"] is True and out["state"] == after and out["how"] == "directly"
    assert printer.commands() == [action]


@pytest.mark.parametrize("action, state", [("pause", "IDLE"), ("pause", "PAUSE"), ("resume", "RUNNING"), ("stop", "FINISH")])
def test_an_action_that_doesnt_fit_isnt_sent(api, printer, action, state):
    printer.status["state"] = state
    with pytest.raises(ToolError, match=f"Nothing to {action}"):
        api.control_print(action)
    assert not printer.sent


def test_an_unconfirmed_stop_says_so_and_isnt_repeated(api, printer):
    printer.mode, printer.status["state"] = "dead", "RUNNING"
    out = api.control_print("stop")
    assert out["confirmed"] is False and out["next_step"].startswith("NOT confirmed") and printer.commands() == ["stop"]


def test_an_unknown_state_is_never_a_confirmed_stop(api, printer, monkeypatch):
    printer.status["state"] = "RUNNING"
    monkeypatch.setattr(control, "send", lambda *_a, **_k: printer.status.update(state=None))
    assert api.control_print("stop")["confirmed"] is False


def test_an_unreachable_printer_sends_the_user_to_it(api, printer, monkeypatch):
    monkeypatch.setattr(api, "_status", lambda: (_ for _ in ()).throw(conn.Unreachable("No answer")))
    with pytest.raises(ToolError, match="NOT done.*stop it on the printer's screen"):
        api.control_print("stop")


def test_studio_is_used_when_only_bambus_apps_may(api, printer, monkeypatch):
    printer.mode = "signed"
    printer.status.update(state="RUNNING", only_bambu_apps_may_control=True)
    pressed = []
    monkeypatch.setattr(api, "_desk", lambda: "desk")
    monkeypatch.setattr(studio_ui, "press_job_button", lambda desk, action: (pressed.append(action), printer.status.update(state="FAILED")))
    out = api.control_print("stop")
    assert out["confirmed"] and "Studio" in out["how"] and pressed == ["stop"] and not printer.sent


def test_studio_is_the_second_try_when_the_printer_didnt_say(api, printer, monkeypatch):
    printer.mode = "signed"
    printer.status.update(state="RUNNING", only_bambu_apps_may_control=None)
    monkeypatch.setattr(api, "_desk", lambda: "desk")
    monkeypatch.setattr(studio_ui, "press_job_button", lambda *_: printer.status.update(state="FAILED"))
    assert "Studio" in api.control_print("stop")["how"] and printer.commands() == ["stop"]


def test_when_neither_way_works_the_reason_about_studio_is_given(api, printer):
    printer.mode = "signed"
    printer.status.update(state="RUNNING", only_bambu_apps_may_control=True)
    out = api.control_print("stop")
    assert out["confirmed"] is False and "Studio can't be used here" in out["problem"]


# ------------------------------------------------------------------ temperatures, fans, filament
@pytest.mark.parametrize("change", [{"bed_c": 121}, {"bed_c": -1}, {"chamber_c": 66}, {"chamber_c": 20}, {"main_nozzle_c": 301},
                                    {"auxiliary_nozzle_c": 261}, {"part_cooling_percent": 101}, {"speed": "sport"}, {},
                                    {"light": "on", "bed_c": 500}])
def test_nothing_is_sent_if_any_value_is_out_of_range(api, printer, change):
    with pytest.raises(ToolError):
        api.adjust_printer(**change)
    assert not printer.sent


def test_the_nozzle_gets_no_hotter_than_its_filament_allows(api, printer):
    printer.status["nozzles"]["main"]["loaded_from"] = "AMS A1"
    printer.status["ams"][0]["trays"][0]["nozzle_temp_range"] = ["190", "230"]
    with pytest.raises(ToolError, match="0 to 230"):
        api.adjust_printer(main_nozzle_c=240)
    api.adjust_printer(main_nozzle_c=230)
    assert printer.sent == [{"command": "set_nozzle_temp", "extruder_index": 1, "target_temp": 230}]


def test_the_light_works_in_every_mode_and_the_rest_says_what_it_needs(api, printer):
    printer.mode = "signed"
    printer.status["only_bambu_apps_may_control"] = True
    assert api.adjust_printer(light="off")["accepted"] == ["light"]
    assert set(printer.commands()) == {"ledctrl"}
    printer.sent.clear()
    with pytest.raises(ToolError, match="Developer Mode"):
        api.adjust_printer(light="on", bed_c=50)
    with pytest.raises(ToolError, match="Developer Mode"):
        api.change_filament("main", "A1")
    assert not printer.sent


def test_filament_goes_only_where_it_fits_and_only_when_idle(api, printer):
    printer.status["ams"][0]["trays"][0]["nozzle_temp_range"] = ["190", "230"]
    for nozzle, slot, words in (("auxiliary", "A1", "feeds the main"), ("main", "B1", "Nothing identified"), ("main", "", "Nothing is loaded")):
        with pytest.raises(ToolError, match=words):
            api.change_filament(nozzle, slot)
    api.change_filament("main", "a1")
    assert [(b["command"], b["ams_id"], b["slot_id"], b["tar_temp"]) for b in printer.sent] == [("ams_change_filament", 0, 0, 210)]
    printer.status["state"] = "RUNNING"
    with pytest.raises(ToolError, match="while nothing is printing"):
        api.change_filament("main", "A1")
    assert len(printer.sent) == 1


# ------------------------------------------------------------------ what goes over the network
def test_spools_are_named_the_way_studio_does():
    slots = {1: "A2", 2: "external spool (auxiliary nozzle)", 4: "B4", 5: "HT-A"}
    out = control.mapping(slots, 5)
    assert out["ams_mapping"] == [1, -1, -1, 7, 128] and out["use_ams"] is True
    assert out["ams_mapping2"] == [{"ams_id": 0, "slot_id": 1}, {"ams_id": 255, "slot_id": 0}, {"ams_id": 255, "slot_id": 255},
                                   {"ams_id": 1, "slot_id": 3}, {"ams_id": 128, "slot_id": 0}]
    assert control.mapping({1: "external spool (main nozzle)"}, 1) == {"use_ams": False, "ams_mapping": [-1],
                                                        "ams_mapping2": [{"ams_id": 254, "slot_id": 0}]}


@pytest.mark.parametrize("answer, error, words", [
    ({"result": "success"}, None, ""),
    ({"result": "failed", "reason": "mqtt message verify failed", "err_code": 84033543}, control.NeedsBambuApp, "Developer Mode"),
    ({"result": "fail", "reason": "busy"}, control.ControlError, "busy"),
    ({"errno": -2}, control.ControlError, "low-temperature"),
])
def test_the_printers_answer_is_taken_at_its_word(answer, error, words):
    if error is None:
        control._verdict(answer)
    else:
        with pytest.raises(error, match=words):
            control._verdict(answer)


class Files:
    """The printer's file server."""
    size_there, error, silent_end = None, None, False

    def __init__(self, device):
        pass

    def store(self, name, path):
        if self.error:
            raise self.error
        if self.silent_end:
            raise TimeoutError

    def size(self, name):
        if self.size_there is None:
            raise ftplib.error_perm("550 not there")
        return self.size_there

    def close(self):
        pass


@pytest.mark.parametrize("server, words", [
    ({"size_there": 5}, None), ({"size_there": 5, "silent_end": True}, None), ({"size_there": 4}, "didn't arrive in full"),
    ({}, "didn't arrive in full"), ({"error": ftplib.error_perm("553 Could not create file.")}, "USB drive"),
    ({"error": ftplib.error_perm("530 Login incorrect.")}, "access code")])
def test_an_upload_counts_only_if_all_of_it_arrived(tmp_path, monkeypatch, server, words):
    path = tmp_path / "a.gcode.3mf"
    path.write_bytes(b"12345")
    monkeypatch.setattr(control, "_FileServer", type("F", (Files,), server))
    if words is None:
        control.upload(DEVICE, path, "A-1.gcode.3mf")
    else:
        with pytest.raises(RuntimeError, match=words):
            control.upload(DEVICE, path, "A-1.gcode.3mf")
    with pytest.raises(ValueError):
        control.upload(DEVICE, path, "../a.gcode.3mf")


# ------------------------------------------------------------------ Studio's own buttons
WANT = {"revision": "KMTRWE", "grams": 5.31, "slots": ["A4"]}
LINES = ["KMTRWE-Test", "16m", "5.31g", "PETG", "A4", "Send"]
MAIN = studio_ui.Window(7, "KMTRWE-Test", 0, 0, 1200, 800)
SEND = studio_ui.Window(7, "Send print job", 100, 50, 700, 660)


class Desk:
    """Studio as it looks from outside. `lines`: what the Send window shows. `ready`: whether its button is green."""

    def __init__(self, lines=LINES, ready=True, scale=1, after_click=(), extra=()):
        self.lines, self.ready, self.scale, self.after_click = lines, ready, scale, list(after_click)
        self.open, self.log, self.buttons = [MAIN, *extra], [], {}

    def pause(self, seconds):
        pass

    def windows(self):
        return list(self.open)

    def picture(self, window):
        im = Image.new("RGB", (int(window.w * self.scale), int(window.h * self.scale)), "white")
        box = [int(v * self.scale) for v in (592, 600, 672, 632)]
        ImageDraw.Draw(im).rectangle(box, fill=(0, 174, 66) if self.ready else (206, 206, 206))
        return im

    def words(self, picture):
        return [studio_ui.Word(t, 10, 20 * i, 100, 20 * i + 10) for i, t in enumerate(self.lines)]

    def open_print_plate(self, window, *, deadline):
        self.keys(window, "print")

    def keys(self, window, name):
        self.log.append(name)
        if name == "print":
            self.open.append(SEND)
        if name == "escape":
            self.open.remove(SEND)

    def click(self, window, x, y, *, deadline=None):
        self.log.append(("click", window.title, round(x), round(y)))
        self.open += self.after_click

    def button(self, window, name):
        return self.buttons.get(name)

    def press(self, element):
        self.log.append(("press", element))
        self.open += self.after_click


@pytest.fixture
def quick(monkeypatch):
    ticks = iter(range(10**6))
    monkeypatch.setattr(studio_ui.time, "monotonic", lambda: next(ticks))


@pytest.mark.parametrize("scale", [1, 2])
def test_the_rehearsal_looks_and_leaves(quick, scale):
    desk = Desk(scale=scale)
    picture, _ = studio_ui.rehearse(desk, "KMTRWE", WANT)
    assert picture.width == 700 * scale and desk.log[-1] == "escape" and not any(isinstance(x, tuple) for x in desk.log)
    assert desk.windows() == [MAIN]


@pytest.mark.parametrize("scale", [1, 2])
def test_send_presses_the_middle_of_the_green_button(quick, scale):
    desk = Desk(scale=scale)
    studio_ui.send(desk, "KMTRWE", WANT)
    assert [x for x in desk.log if isinstance(x, tuple)] == [("click", "Send print job", 632, 616)]


@pytest.mark.parametrize("lines, ready, words", [
    (["Benchy", "5.31g", "A4"], True, "doesn't show the name"),
    (["KMTRWE-Test", "50.31g", "A4"], True, "50.31 g instead of 5.31"),
    (["KMTRWE-Test", "5.31g"], True, "doesn't show spool A4"),
    (["KMTRWE-Test", "5.31g", "A4", "B2"], True, "also shows spool B2"),
    (["KMTRWE-Test", "A4"], True, "amount can't be read"),
    (LINES, False, "Send button can't be pressed"),
])
def test_anything_unexpected_in_the_send_window_stops_it(quick, lines, ready, words):
    desk = Desk(lines, ready)
    with pytest.raises(studio_ui.Refused, match=words) as e:
        studio_ui.send(desk, "KMTRWE", WANT)
    assert e.value.picture is not None and desk.log[-1] == "escape" and not any(isinstance(x, tuple) for x in desk.log)


def test_studios_questions_are_left_to_the_user(quick):
    question = studio_ui.Window(7, "Warning", 0, 0, 300, 200)
    desk = Desk(after_click=[question])
    with pytest.raises(studio_ui.Refused, match="asking something.*Warning"):
        studio_ui.send(desk, "KMTRWE", WANT)
    assert len([x for x in desk.log if isinstance(x, tuple)]) == 1
    desk = Desk(extra=[question])
    with pytest.raises(studio_ui.Refused, match="showing 'Warning'"):
        studio_ui.rehearse(desk, "KMTRWE", WANT)
    assert not desk.log


def test_stopping_in_studio_also_answers_its_question(quick):
    asked = studio_ui.Window(7, "Cancel print", 300, 300, 300, 150)
    desk = Desk(["Are you sure you want to stop this print?", "Yes", "No"], after_click=[asked])
    desk.buttons = {"Stop": "stop button", "Pause": "pause button"}
    studio_ui.press_job_button(desk, "stop")
    assert desk.log[0] == ("press", "stop button") and desk.log[1][:2] == ("click", "Cancel print")
    desk = Desk()
    desk.buttons = {"Pause": "pause button"}
    studio_ui.press_job_button(desk, "pause")
    assert desk.log == [("press", "pause button")]
    with pytest.raises(control.ControlError):
        studio_ui.press_job_button(Desk(), "stop")


def test_a_print_through_studio(api, printer, quick, monkeypatch):
    printer.mode = "signed"
    printer.status["only_bambu_apps_may_control"] = True
    desk = Desk()
    opened = []

    def open_file(path):
        name = path.name.removesuffix(".gcode.3mf")
        desk.lines = [name, "3 g", "A1", "Send"]
        desk.open = [studio_ui.Window(7, name, 0, 0, 1200, 800)]
        opened.append(name)
        return "opened", ""

    monkeypatch.setattr(api, "_desk", lambda: desk)
    monkeypatch.setattr(api.slicer, "open_in_studio", open_file)
    out = offer(api)
    assert len(out) == 3 and out[1].data.startswith(b"\x89PNG") and "Bambu Studio" in out[-1]["sent_by"]
    assert not any(isinstance(x, tuple) for x in desk.log)
    click = desk.click

    def started(*a, **kwargs):
        click(*a, **kwargs)
        printer.status.update(state="PREPARE", job=opened[0])

    desk.click = started
    assert api.start_print("Sample", confirm=out[-1]["confirm"])[0]["status"] == "started"
    assert not printer.sent and not printer.files and len(opened) == 1
    printer.status.update(state="IDLE", job=None)
    desk.ready = False
    out = api.start_print("Sample")
    assert out[-1]["status"] == "not_started" and out[0].data.startswith(b"\x89PNG") and not api._pending


def test_start_print_shows_its_pictures_over_mcp(api, printer):
    import asyncio
    out = asyncio.run(api.mcp.call_tool("start_print", {"project": "Sample"}))
    content = out.content if hasattr(out, "content") else out
    assert [c.type for c in content] == ["image", "text"] and "waiting_for_yes" in content[-1].text
