"""What x2d.5 changed after the review of x2d.4. The printer, the Mac's own programs and the command-line apps are
stand-ins. Everything that slices uses real Studio on the command line."""
import json
import re
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from bambu_mcp import confirm, printer, setup_cli, slicer, toolpath
from bambu_mcp import connection as conn
from bambu_mcp import threemf as mf
from test_connection import PIN, SERIAL, config, modify
from test_everyday_projects import CUSTOM, add, events
from test_x2d_regressions import api, checked, idle_status, make_project
from test_x2d_studio_regressions import PETG, PLA, create, studio


# ---------------------------------------------------------------- which slice is current
def test_copies_of_an_old_slice_are_recognised(studio, models, monkeypatch, tmp_path):
    studio.CONFIG.write_text(json.dumps({"export_dir": str(tmp_path / "out")}))
    monkeypatch.setattr(studio, "_status", idle_status)
    create(studio, models, n=1)
    studio.slice("Check")
    studio.export_project("Check", "copy.gcode.3mf", sliced=True)
    copy = tmp_path / "out" / "copy.gcode.3mf"
    fresh = studio.inspect_sliced_file(str(copy))
    assert "Check" in fresh["origin"] and not any("Stale" in x for x in fresh["check"]["problems"])
    studio.set_settings("Check", {"wall_loops": 5})
    old = studio.inspect_sliced_file(str(copy))
    assert old["check"]["status"] == "blocked" and any("Stale" in x for x in old["check"]["problems"])
    for call in (studio.open_sliced_file, studio.preview_sliced_file):
        with pytest.raises(studio.ToolError, match="(?i)stale"):
            call(str(copy))
    studio.undo("Check")  # every undo asks for a new slice, here as well
    assert any("Stale" in x for x in studio.inspect_sliced_file(str(copy))["check"]["problems"])


def test_half_a_print_is_not_opened(studio, models, monkeypatch, tmp_path):
    monkeypatch.setattr(studio, "_status", idle_status)
    create(studio, models, n=1)
    whole, half = Path(studio.slice("Check")["file"]), tmp_path / "half.gcode.3mf"
    with zipfile.ZipFile(whole) as z, zipfile.ZipFile(half, "w", zipfile.ZIP_DEFLATED) as o:
        for n in z.namelist():
            data = z.read(n)
            if n.endswith(".gcode"):
                data = data[:len(data) // 2]
            if not n.endswith(".md5"):
                o.writestr(n, data)
    out = studio.inspect_sliced_file(str(half))
    assert out["check"]["status"] == "blocked" and any("incomplete" in x for x in out["check"]["problems"])
    with pytest.raises(studio.ToolError, match="isn't a whole print"):
        studio.open_sliced_file(str(half))


# ---------------------------------------------------------------- pauses
def test_a_pause_comes_after_the_height_that_was_asked_for(studio, models, monkeypatch):
    create(studio, models, n=1)
    out = studio.set_layer_pauses("Check", [5, 7.3], message="magnets")
    assert out["pauses_when_mm_tall"] == [5, 7.2]
    done = studio.slice("Check")
    with zipfile.ZipFile(done["file"]) as z:
        lines = z.read("Metadata/plate_1.gcode").decode().splitlines()
    height, tall = 0.0, []
    for line in lines:
        if line.startswith("; Z_HEIGHT: "):
            below, height = height, float(line.split()[-1])
        elif line == "M400 U1":
            tall.append(below)  # the layer that ends at `height` hasn't been printed yet
    assert tall == [5, 7.2]
    monkeypatch.setattr(studio, "_status", idle_status)
    assert any("pauses when it is 5, 7.2 mm tall" in n for n in studio.check_print("Check")["notes"])
    left = studio.set_layer_pauses("Check", remove_at_mm=[5.2])
    assert [e["height_mm"] for e in left["layer_events"]] == [7.4]


@pytest.mark.parametrize("tall", [0.1, 10, 11, -1, float("nan")])
def test_pauses_that_cannot_happen_are_refused(studio, models, tall):
    create(studio, models, n=1)
    before = studio._load("Check").path.read_bytes()
    with pytest.raises(studio.ToolError):
        studio.set_layer_pauses("Check", [tall])
    assert studio._load("Check").path.read_bytes() == before


def test_studio_ignores_pauses_object_by_object(studio, models):
    create(studio, models, n=1)
    studio.set_settings("Check", {"print_sequence": "by object"})
    studio.set_layer_pauses("Check", [5])
    assert "notice" not in studio.slice("Check")  # a single object is printed layer by layer anyway
    studio.add_models("Check", [str(models / "knob.stl")], auto_arrange=False)
    studio.move_object("Check", "base", x=70, y=70)
    studio.move_object("Check", "knob", x=200, y=200)
    assert "object by object" in studio.slice("Check")["notice"]
    with pytest.raises(studio.ToolError, match="object by object"):
        studio.set_layer_pauses("Check", [6])


def test_studios_choice_of_layer():
    layers = [0.2, 0.4, 0.6, 0.8]
    assert [toolpath.acting_layer(layers, z) for z in (0.05, 0.4, 0.45, 0.5, 0.79, 0.8, 0.9)] == [0.2, 0.4, 0.4, 0.6, 0.8, 0.8, None]


# ---------------------------------------------------------------- approving custom G-code
@pytest.mark.parametrize("answer, status", [(confirm.DECLINED, "declined"), (confirm.NO_ANSWER, "needs_approval")])
def test_the_person_at_the_mac_has_the_last_word(api, monkeypatch, answer, status):
    api.CONFIG.write_text(json.dumps({**json.loads(api.CONFIG.read_text()), "confirm_custom_gcode": True}))
    source = make_project(api).path
    add(source, **{mf.LAYER_EVENTS: events(CUSTOM)})
    text = api.import_project(str(source), "Hot")["custom_gcode"][0]["approve_with"]
    shown = []
    monkeypatch.setattr(confirm, "on_this_mac", lambda name, commands: shown.append((name, commands)) or answer)
    out = api.import_project(str(source), "Hot", approve_custom_gcode=[text])
    assert out["status"] == status and not (api.WORKSPACE / "Hot").exists()
    assert shown[0][0] == source.name and shown[0][1][0]["commands"][0]["command"] == "M104 S299"
    assert api.import_project(str(source), "Cold", drop_custom_gcode=True)["project"] == "Cold"


def test_approval_in_terminal_covers_one_exact_file(api, monkeypatch, capsys):
    source = make_project(api).path
    add(source, **{mf.LAYER_EVENTS: events(CUSTOM)})
    monkeypatch.setattr(confirm, "on_this_mac", lambda *_: pytest.fail("already answered"))
    with pytest.raises(ValueError, match="Terminal"):
        api._approve_in_terminal(source)
    monkeypatch.setattr(conn, "at_terminal", lambda: True)
    monkeypatch.setattr("builtins.input", lambda _: "y")  # only the whole word counts
    api._approve_in_terminal(source)
    assert api.import_project(str(source), "Hot")["status"] == "needs_approval"
    monkeypatch.setattr("builtins.input", lambda _: "yes")
    api._approve_in_terminal(source)
    assert "M104 S299" in capsys.readouterr().out
    assert api.import_project(str(source), "Hot")["project"] == "Hot"
    other = source.with_name("other.3mf")
    with zipfile.ZipFile(source) as z, zipfile.ZipFile(other, "w") as o:
        for n in z.namelist():
            o.writestr(n, z.read(n).replace(b"S299", b"S298"))
    assert api.import_project(str(other), "Other")["status"] == "needs_approval"


def test_the_dialog_shows_every_command(monkeypatch):
    monkeypatch.setattr(confirm.sys, "platform", "darwin")
    calls = []
    monkeypatch.setattr(confirm.subprocess, "run", lambda cmd, **kw: calls.append((cmd, kw)) or
                        SimpleNamespace(returncode=0, stdout="allowed\n"))
    item = {"plate": 1, "height_mm": 4, "commands": [{"command": 'M117 "x" & do shell script', "does": "shows a message"}]}
    assert confirm.on_this_mac("a.3mf", [item]) == confirm.ALLOWED
    (cmd, kw), = calls
    assert 'M117 "x" & do shell script' in cmd[2] and "shell script" not in kw["input"]  # text, never part of the script
    assert confirm.on_this_mac("a.3mf", [{**item, "commands": item["commands"] * 40}]) == confirm.NO_ANSWER and len(calls) == 1


# ---------------------------------------------------------------- reusing settings, adding files
def test_one_new_filament_resets_only_that_one(studio, models):
    create(studio, models)
    studio.set_settings("Check", {"curr_bed_type": "High Temp Plate"})
    source = str(studio._load("Check").path)
    out = studio.new_project("Next", [str(models / "base.stl")], settings_from=source, filaments=["Bambu PLA Matte", PETG])
    new, old = studio._load("Next"), studio._load("Check")
    assert new.settings["curr_bed_type"] == "High Temp Plate"
    assert new.settings["filament_colour"][1] == old.settings["filament_colour"][1]
    assert new.filament_nozzles(1) == old.filament_nozzles(1)
    assert any("Filament 1 differs" in n for n in out["notes"])


def parts(*materials, colors=None):
    return dict(filaments=list(materials), colors=colors or ["#FFFFFF", "#888888"][:len(materials)],
                nozzles=["main", "auxiliary"][:len(materials)])


def extruders(studio, name):
    proj = studio._load(name)
    return {o.name.split(".")[0]: sorted(proj.filament_refs(o.id)) for o in proj.objects()}


def test_added_parts_find_their_own_material(studio, models):
    both = [str(models / "base.stl"), str(models / "knob.stl")]
    studio.new_project("Parts", both, **parts(PLA, PETG))
    studio.set_object_settings("Parts", "knob", {"extruder": 2})
    source = str(studio._load("Parts").path)
    studio.new_project("Swapped", [str(models / "base.stl")], filaments=[PETG, PLA], nozzles=["auxiliary", "main"],
                       colors=["#888888", "#FFFFFF"])
    studio.add_models("Swapped", [source])
    proj = studio._load("Swapped")
    refs = [(o.name, sorted(proj.filament_refs(o.id))) for o in proj.objects()]
    assert sorted(r for _, r in refs) == [[1], [1], [2]] and [r for n, r in refs if "knob" in n] == [[1]]  # 1 is PETG here
    # a project without the second material: refused, unless told where it goes
    studio.new_project("Single", [str(models / "base.stl")], filaments=[PLA])
    before = studio._load("Single").path.read_bytes()
    with pytest.raises(studio.ToolError, match="PETG HF"):
        studio.add_models("Single", [source])
    assert studio._load("Single").path.read_bytes() == before
    studio.add_models("Single", [source], filament_slots=[1, 1])
    assert set(map(tuple, extruders(studio, "Single").values())) == {(1,)}
    assert studio.slice("Single")["plates"][0]["has_toolpath"]
    with pytest.raises(studio.ToolError, match="filaments 1 to 1"):
        studio.add_models("Single", [source], filament_slots=[1, 2])


def test_paint_counts_as_a_material(studio, models, tmp_path):
    studio.new_project("Parts", [str(models / "base.stl")], **parts(PLA, PETG))
    painted = tmp_path / "painted.3mf"
    with zipfile.ZipFile(studio._load("Parts").path) as z, zipfile.ZipFile(painted, "w") as o:
        for n in z.namelist():
            data = z.read(n)
            if n.startswith("3D/Objects"):
                data = re.sub(rb"<triangle ([^/]*?)/>", rb'<triangle \1 paint_color="8"/>', data, count=2)
            o.writestr(n, data)
    assert mf.Project(painted).painted_filaments() == {2}
    studio.new_project("Single", [str(models / "base.stl")], filaments=[PLA])
    studio.new_project("Swapped", [str(models / "base.stl")], filaments=[PETG, PLA], colors=["#888888", "#FFFFFF"])
    for name, slots, reason in (("Single", None, "PETG HF"), ("Single", [1], "painted"), ("Swapped", None, "painted")):
        with pytest.raises(studio.ToolError, match=reason):
            studio.add_models(name, [str(painted)], filament_slots=slots)
    studio.add_models("Parts", [str(painted)])
    assert {f["slot"] for f in studio.slice("Parts")["plates"][0]["filaments"]} == {1, 2}


@pytest.mark.parametrize("code, slots", [("4", {1}), ("8", {2}), ("0C", {3}), ("1C", {4}), ("DC", {16}), ("4008", {1, 2}), ("88841", {1, 2})])
def test_reading_studios_paint(code, slots):
    fake = SimpleNamespace(files={"3D/a.model": f'<triangle v1="0" paint_color="{code}"/>'.encode()})
    assert mf.Project.painted_filaments(fake) == slots


def test_pauses_of_an_added_file_are_mentioned(studio, models):
    studio.new_project("Nut", [str(models / "knob.stl")], filaments=[PLA])
    studio.set_layer_pauses("Nut", [6])
    create(studio, models, n=1)
    out = studio.add_models("Check", [str(studio._load("Nut").path)])
    assert any("pause at 6.2 mm" in n for n in out["notes"]) and not studio._load("Check").layer_events()


def test_losing_a_material_is_said_out_loud(studio, models):
    both = [str(models / "base.stl"), str(models / "knob.stl")]
    studio.new_project("Parts", both, **parts(PLA, PETG))
    studio.set_object_settings("Parts", "knob", {"extruder": 2})
    out = studio.new_project("One", [str(studio._load("Parts").path)], filaments=[PLA])
    assert any("PETG HF" in n and "filament 1" in n for n in out["notes"])


# ---------------------------------------------------------------- settings
def test_a_filament_setting_changes_for_the_nozzle_in_use(studio, models):
    create(studio, models)
    key = "filament_max_volumetric_speed"

    def values():
        s = studio._load("Check").settings
        return {(int(o), v.split()[0]): x for x, o, v in zip(s[key], s["filament_self_index"], s["filament_extruder_variant"])
                if "Standard" in v}

    before = values()
    out = studio.set_settings("Check", {key: 7})
    after = values()
    assert (float(after[1, "Direct"]), float(after[2, "Bowden"])) == (7, 7)
    assert after[1, "Bowden"] == before[1, "Bowden"] and after[2, "Direct"] == before[2, "Direct"]
    assert any("other nozzle" in n for n in out["notes"])
    studio.set_settings("Check", {key: 6}, nozzle="both")
    assert set(map(float, values().values())) == {6}


def test_a_list_for_one_object_needs_the_right_length(studio, models):
    create(studio, models)
    with pytest.raises(studio.ToolError, match="value"):
        studio.set_object_settings("Check", "base", {"outer_wall_speed": [30]})
    with pytest.raises(studio.ToolError, match="value"):
        studio.set_object_settings("Check", "base", {"wall_loops": [3, 3]})


# ---------------------------------------------------------------- pairing
CAM = "c" * 64


@pytest.fixture
def person(config, monkeypatch, report):
    """Someone at a terminal. `answers` are typed in order; `camera` is the certificate the camera shows."""
    state = SimpleNamespace(answers=["y"], asked=[], camera=CAM, picture=b"jpeg", sent=[])

    def fingerprint(ip, port, **_):
        if port == 8883:
            return PIN
        if state.camera is None:
            raise ConnectionRefusedError
        return state.camera

    def snapshot(ip, code, *, fingerprint, timeout=None):
        state.sent.append(fingerprint)
        if state.picture is None:
            raise printer.AuthenticationError("no")
        return state.picture

    def typed(question):
        state.asked.append(question)
        return state.answers.pop(0)

    monkeypatch.setattr(conn, "at_terminal", lambda: True)
    monkeypatch.setattr(printer, "certificate_fingerprint", fingerprint)
    monkeypatch.setattr(printer, "fetch_report", lambda *a, **kw: report())
    monkeypatch.setattr(printer, "camera_snapshot", snapshot)
    monkeypatch.setattr("builtins.input", typed)
    modify(config, printer={"paired_serial": "", "mqtt_sha256": "", "camera_sha256": ""})
    state.saved = lambda: json.loads(config.read_text())["printer"]
    return state


@pytest.mark.parametrize("answer, picture, pinned", [("y", b"jpeg", CAM), ("y", None, ""), ("n", b"jpeg", "")])
def test_another_camera_certificate_needs_its_own_yes(config, person, capsys, answer, picture, pinned):
    person.answers, person.picture = ["y", answer], picture
    conn.pair(config)
    assert person.saved()["mqtt_sha256"] == PIN and person.saved()["camera_sha256"] == pinned
    assert len(person.asked) == 2 and CAM in capsys.readouterr().out and person.sent == ([CAM] if answer == "y" else [])


def test_the_same_certificate_needs_no_second_question(config, person):
    person.camera = PIN
    conn.pair(config)
    assert len(person.asked) == 1 and person.saved()["camera_sha256"] == PIN


def test_pairing_again_keeps_a_trusted_camera(config, person):
    modify(config, printer={"paired_serial": SERIAL, "mqtt_sha256": PIN, "camera_sha256": CAM})
    person.camera = None  # live view happens to be off
    conn.pair(config)
    assert person.saved()["camera_sha256"] == CAM
    person.camera, person.answers = CAM, ["y"]
    conn.pair(config)  # already trusted: no second question
    assert len(person.asked) == 2 and person.saved()["camera_sha256"] == CAM


def test_a_new_printer_replaces_everything_only_when_it_works(config, person, monkeypatch):
    modify(config, printer={"paired_serial": SERIAL, "mqtt_sha256": PIN, "camera_sha256": CAM}, model_dir="/models")
    before = config.read_text()
    new = "20PNEWPRINTER99"
    monkeypatch.setattr(printer, "discover", lambda *_: [{"ip": "192.168.222.33", "serial": new, "name": "Two"}])
    monkeypatch.setattr(printer, "access_code_from_studio", lambda _: None)
    monkeypatch.setattr("getpass.getpass", lambda _: "other-code")
    person.camera, person.answers = PIN, ["n"]
    with pytest.raises(conn.ConfigurationError, match="cancelled"):
        conn.pair(config, new_printer=True)
    assert config.read_text() == before
    person.answers = ["y"]
    conn.pair(config, new_printer=True)
    saved = json.loads(config.read_text())
    assert saved["model_dir"] == "/models" and "dummy-value" not in config.read_text()
    assert (saved["printer"]["serial"], saved["printer"]["ip"], saved["printer"]["access_code"]) == (new, "192.168.222.33", "other-code")


# ---------------------------------------------------------------- adding it to the apps
@pytest.fixture
def codex(monkeypatch):
    """A command-line app with its own list of servers. `refuses` names the entries it won't add."""
    state = SimpleNamespace(servers={}, refuses=set(), lowest=99)

    def run(cmd, **_):
        verb, args = cmd[2], cmd[3:]
        ok, out = True, ""
        if verb == "get":
            ok = args[0] in state.servers
            out = " ".join(state.servers.get(args[0], []))
        elif verb == "remove":
            ok = state.servers.pop(args[0], None) is not None
        else:
            name = args[args.index("--") - 1]
            if name in state.servers:
                ok, out = False, f"MCP server {name} already exists"
            elif name in state.refuses:
                ok, out = False, "not allowed"
            else:
                state.servers[name] = args[args.index("--") + 1:]
        state.lowest = min(state.lowest, len(state.servers))
        return SimpleNamespace(returncode=0 if ok else 1, stdout=out, stderr="")

    monkeypatch.setattr(setup_cli.shutil, "which", lambda name: name)
    monkeypatch.setattr(setup_cli, "_cli_entry", lambda tool, name: (
        {"command": state.servers[name][0], "args": state.servers[name][1:]} if name in state.servers else None))
    monkeypatch.setattr(setup_cli.subprocess, "run", run)
    monkeypatch.setattr("builtins.input", lambda *_: "y")
    state.add = lambda: setup_cli.add_to_cli("codex", "Codex", [])
    return state


def test_an_app_is_never_left_without_the_connector(codex):
    codex.servers = {"bambu-x2d": ["old"]}
    assert codex.add() and codex.servers == {"bambu-x2d": setup_cli.COMMAND} and codex.lowest == 1
    assert codex.add() and codex.lowest == 1  # already right: nothing to do
    codex.servers, codex.refuses = {"bambu-x2d": ["old"]}, {"bambu-x2d-new"}
    assert not codex.add() and codex.servers == {"bambu-x2d": ["old"]}
    codex.refuses = {"bambu-x2d"}
    assert not codex.add() and codex.servers == {"bambu-x2d-new": setup_cli.COMMAND}
    codex.servers, codex.refuses = {"bambu-x2d": ["old"], "bambu-x2d-new": ["left behind"]}, set()
    assert codex.add() and codex.servers == {"bambu-x2d": setup_cli.COMMAND}


def test_changes_made_while_a_question_is_open_survive(tmp_path, monkeypatch):
    path = tmp_path / "claude.json"
    path.write_text(json.dumps({"mcpServers": {}}))

    def answer(_):
        path.write_text(json.dumps({"mcpServers": {"other": {"command": "x"}}, "theme": "dark"}))
        return "y"

    monkeypatch.setattr("builtins.input", answer)
    assert setup_cli.add_to_claude_app(path)
    data = json.loads(path.read_text())
    assert set(data["mcpServers"]) == {"other", setup_cli.NAME} and data["theme"] == "dark"


# ---------------------------------------------------------------- Studio on the Mac
@pytest.mark.parametrize("window, status", [("{file}", "second_window"), (None, "requested"), ("/other/file.3mf", "revealed")])
def test_only_a_studio_with_this_file_confirms_it(monkeypatch, tmp_path, window, status):
    path, calls = tmp_path / "abc-Knob.3mf", []

    def run(cmd, **_):
        calls.append(cmd)
        return SimpleNamespace(returncode=0, stdout="blocked:busy" if cmd[0] == "osascript" else "", stderr="")

    def windows():
        started = any(c[:2] == ["open", "-a"] for c in calls)
        return [(100, None)] + ([(200, window and window.format(file=path))] if started else [])

    monkeypatch.setattr(slicer.subprocess, "run", run)
    monkeypatch.setattr(slicer.time, "sleep", lambda _: None)
    monkeypatch.setattr(slicer, "studio_gui_instances", windows)
    monkeypatch.setattr(slicer, "_reuses_one_window", lambda: False)
    assert slicer.open_in_studio(path) == (status, "busy")


@pytest.mark.parametrize("answer, inside", [("denied\n", True), ("fine\n", False), ("", False)])
def test_a_sandbox_is_named_before_studio_crashes(monkeypatch, answer, inside):
    ran = []

    def run(cmd, **_):
        ran.append(cmd)
        return SimpleNamespace(returncode=0, stdout=answer if "-I" in cmd else "", stderr="")

    monkeypatch.setattr(slicer.sys, "platform", "darwin")
    monkeypatch.setattr(slicer, "BAMBU", Path(__file__))
    monkeypatch.setattr(slicer.subprocess, "run", run)
    slicer.sandboxed.cache_clear()
    try:
        if inside:
            with pytest.raises(slicer.SlicerError, match="sandbox"):
                slicer.run_cli(["--load-settings", "x"])
            assert len(ran) == 1
        else:
            slicer.run_cli(["--load-settings", "x"])
        slicer.run_cli(["--slice", "0", "x"])  # slicing alone isn't stopped
    finally:
        slicer.sandboxed.cache_clear()
