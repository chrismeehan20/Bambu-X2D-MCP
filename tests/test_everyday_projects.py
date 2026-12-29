"""Things people normally do that must keep working: layer pauses, files with an old slice, ordinary settings, spools that
aren't Bambu's, and the setup questions. The first part needs no Studio."""
import json
import re
import zipfile
from pathlib import Path
from xml.etree import ElementTree as ET

import pytest

from bambu_mcp import preflight, setup_cli, slicer
from bambu_mcp import threemf as mf
from test_x2d_regressions import api, make_project
from test_x2d_studio_regressions import PETG, PLA, create, studio


def events(*layers: dict, plate=1) -> bytes:
    root = ET.Element("custom_gcodes_per_layer")
    pl = ET.SubElement(root, "plate")
    ET.SubElement(pl, "plate_info", id=str(plate))
    for layer in layers:
        ET.SubElement(pl, "layer", {"extruder": "1", "color": "", "extra": "", "gcode": "", **layer})
    ET.SubElement(pl, "mode", value="MultiAsSingle")
    return ET.tostring(root)


PAUSE = {"top_z": "5", "type": "1", "gcode": "M400 U1", "extra": "Drop in magnets"}
CUSTOM = {"top_z": "4", "type": "4", "extra": "M104 S299"}


def add(path, **files):
    with zipfile.ZipFile(path, "a") as z:
        for name, data in files.items():
            z.writestr(name.replace("__", "/"), data)


# ---------------------------------------------------------------- layer events
def test_pauses_and_changes_are_kept_but_carry_no_commands(api, tmp_path):
    source = make_project(api).path
    add(source, **{mf.LAYER_EVENTS: events(
        {**PAUSE, "extra": "x\nM104 S301\n;", "gcode": "M104 S302"}, {"top_z": "6", "type": "0", "extra": "M104 S303"},
        {"top_z": "7", "type": "2", "extruder": "1", "gcode": "M104 S304"}, {"top_z": "8", "type": "3", "extra": "M104 S305"})})
    out = api.import_project(str(source), "Kept")
    assert [(e["height_mm"], e["event"]) for e in out["layer_events"]] == [
        (5, "pause"), (6, "colour change"), (7, "filament change"), (8, "printer template")]
    stored = ET.fromstring(api._load("Kept").files[mf.LAYER_EVENTS])
    pause, *others = stored.iter("layer")
    assert "\n" not in pause.get("extra") and ";" not in pause.get("extra") and pause.get("gcode") == ""
    assert all(layer.get("extra") == "" and "M104" not in layer.get("gcode") for layer in others)


def test_custom_gcode_can_be_left_out(api):
    source = make_project(api).path
    add(source, **{mf.LAYER_EVENTS: events(PAUSE, CUSTOM)})
    out = api.import_project(str(source), "Dropped", drop_custom_gcode=True)
    assert "4 mm" in out["notes"][0] and [e["event"] for e in out["layer_events"]] == ["pause"]
    assert b"S299" not in b"".join(api._load("Dropped").files.values())


def test_older_studio_files_and_empty_lists(api):
    old = events({"top_z": "3", "gcode": "M601"}, {"top_z": "4", "gcode": "tool_change"})
    assert [layer.get("type") for layer in ET.fromstring(mf._clean_events(old, False)[0]).iter("layer")] == ["1", "2"]
    custom = events({"top_z": "3", "gcode": "M106 S255"})
    assert [x.get("extra") for x in ET.fromstring(mf._clean_events(custom, False)[0]).iter("layer")] == ["M106 S255"]
    assert mf._clean_events(events(), False) == (None, [])  # Studio writes the file even without any entries
    with pytest.raises(ValueError, match="height"):
        mf._clean_events(events({**PAUSE, "top_z": "nan"}), False)


def test_a_filament_change_counts_as_using_that_filament(api):
    source = make_project(api).path
    add(source, **{mf.LAYER_EVENTS: events({"top_z": "5", "type": "2", "extruder": "2"})})
    project = mf.Project(source)
    assert project.filaments_used(1) == {1, 2} and project.filaments_used(2) == {1}


# ---------------------------------------------------------------- old slices
def test_an_old_slice_is_left_out(api):
    project = make_project(api)
    ET.SubElement(project.msettings.find("plate"), "metadata", key="gcode_file", value="Metadata/plate_1.gcode")
    project.save()
    rels = (f'<Relationships xmlns="{mf.NS_REL}"><Relationship Target="/Metadata/plate_1.gcode" Id="rel-1" Type="gcode"/>'
            '</Relationships>')
    add(project.path, **{"Metadata__plate_1.gcode": "G1 X1", "Metadata__plate_1.gcode.md5": "0" * 32,
                         "Metadata___rels__model_settings.config.rels": rels,
                         "Metadata__slice_info.config": "<config><header/><plate><metadata key='index' value='1'/></plate></config>"})
    before = project.path.read_bytes()
    out = api.import_project(str(project.path), "Clean")
    assert out["notes"] == [mf.OLD_SLICE_NOTE] and project.path.read_bytes() == before
    with zipfile.ZipFile(api._pdir("Clean") / "project.3mf") as z:
        assert not [n for n in z.namelist() if "gcode" in n or "model_settings.config.rels" in n]
        assert b"<plate" not in z.read("Metadata/slice_info.config")
    assert api._load("Clean").cleaned == []


def test_a_file_with_only_a_slice_says_so(api):
    project = make_project(api)
    build = project._build()
    for item in list(build):
        build.remove(item)
    project.save()
    add(project.path, **{"Metadata__plate_1.gcode": "G1 X1"})
    with pytest.raises(api.ToolError, match="only a finished slice"):
        api.import_project(str(project.path), "Only")


# ---------------------------------------------------------------- spools
NEED = {"type": "PLA", "nozzle": "main", "color": "#FFFFFF", "grams": 30, "slot": 1, "filament_id": "GFA00"}
SPOOL = {"type": "PLA", "feeds": "main", "color": "#FFFFFF", "slot": "A1", "filament_id": "GFA00", "remaining_grams": 500}
OTHER = {**SPOOL, "remaining_grams": None, "filament_id": "GFL99", "loose_grade": True, "name": "Generic PLA"}


def match(filaments, spools):
    notes = []
    rows, problems, unknown = preflight.match_spools(filaments, spools, notes)
    return [r["loaded_in"] and r["loaded_in"][:2] for r in rows], problems, unknown, notes


def test_what_the_printer_cannot_know_is_a_note():
    slots, problems, unknown, notes = match([NEED], [OTHER])
    assert slots == ["A1"] and not problems and not unknown
    assert any("how much is left" in n for n in notes) and any("different PLA preset" in n for n in notes)
    # a tagged spool that is known to be another product is still refused
    assert match([NEED], [{**SPOOL, "filament_id": "GFA01"}])[1]
    # a spool with a known, sufficient amount is preferred
    assert match([NEED], [OTHER, {**SPOOL, "slot": "A2"}])[0] == ["A2"]


def test_colour_matters_only_where_it_changes_the_print():
    grey = {**SPOOL, "color": "#F0F0F0"}
    red = {**SPOOL, "color": "#C00000", "slot": "A2"}
    assert match([NEED], [red])[2] == [] and match([NEED], [red])[3]
    second = {**NEED, "slot": 2, "color": "#000000"}
    assert match([NEED, second], [grey, {**SPOOL, "color": "#000000", "slot": "A3"}])[2] == []
    assert any("Purge" in u for u in match([NEED, second], [grey, red])[2])
    short = {**SPOOL, "remaining_grams": 3}
    assert any("only about 3 g" in u for u in match([NEED], [short, red])[2])


# ---------------------------------------------------------------- opening files in Studio
def test_the_open_script_cleans_up_only_after_itself():
    script = slicer._LOAD_SCRIPT
    body = script[script.index("on loadProject("):]
    before, after = body.split("click itemToOpen", 1)
    assert "chooser " not in re.findall(r'return "([^"]*)', before)  # nothing of ours is open yet
    entry = after[after.index("-- The path field must belong"):after.index("-- Confirm the project really loaded")]
    returns = re.findall(r'return "([^"]*)', entry)
    assert len(returns) > 10 and all(r.startswith("chooser ") for r in returns)
    assert body.index('starts with "* " then return "blocked:') < body.index("click itemToOpen")  # unsaved work is safe
    assert script.count("closeOurChooser(p)") == 2  # its definition and one call, for our own chooser
    assert 'if t starts with "* "' in script


# ---------------------------------------------------------------- setup
def test_adding_to_the_claude_app_keeps_everything_else(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr("builtins.input", lambda _: "")
    path = tmp_path / "Claude" / "claude_desktop_config.json"
    setup_cli.add_to_claude_app(path)
    assert set(json.loads(path.read_text())["mcpServers"]) == {"bambu-x2d"}
    path.write_text(json.dumps({"mcpServers": {"other": {"command": "x"}}, "keep": 1}))
    setup_cli.add_to_claude_app(path)
    data = json.loads(path.read_text())
    assert data["keep"] == 1 and set(data["mcpServers"]) == {"other", "bambu-x2d"}
    assert len(list(path.parent.glob("*.backup-*.json"))) == 1
    setup_cli.add_to_claude_app(path)
    assert "already added" in capsys.readouterr().out
    path.write_text("{broken")
    setup_cli.add_to_claude_app(path)
    assert path.read_text() == "{broken"


def test_an_older_config_is_offered_the_features_it_had_off(tmp_path, monkeypatch):
    path = tmp_path / "config.json"
    path.write_text(json.dumps({"allow_gui": False, "allow_camera": True, "model_dir": "x"}))
    monkeypatch.setattr("builtins.input", lambda _: "n")
    setup_cli.offer_features(path)
    assert json.loads(path.read_text())["allow_gui"] is False
    monkeypatch.setattr("builtins.input", lambda _: "")
    setup_cli.offer_features(path)
    assert json.loads(path.read_text()) == {"allow_gui": True, "allow_camera": True, "model_dir": "x"}


# ---------------------------------------------------------------- with real Studio
def test_ordinary_settings_can_be_changed_and_survive_a_quality_change(studio, models):
    create(studio, models)
    wanted = {"flush_into_infill": 1, "thick_bridges": 1, "wall_sequence": "outer wall/inner wall", "precise_outer_wall": 1,
              "timelapse_type": 1, "flush_multiplier": 0.8, "wipe_tower_x": 150}
    studio.set_settings("Check", wanted)
    studio.set_settings("Check", {"pressure_advance": 0.03, "enable_pressure_advance": 1, "filament_z_hop": 0.2}, filament=2)
    before = studio.get_settings("Check", [*wanted, "pressure_advance"])
    out = studio.change_presets("Check", process="0.16mm Standard")
    assert not [n for n in out.get("notes", []) if "Reset" in n]
    assert studio.get_settings("Check", [*wanted, "pressure_advance"]) == before
    assert studio.slice("Check")["plates"][0]["has_toolpath"]


@pytest.mark.parametrize("key, hint", [("retraction_length", "filament_retraction_length"), ("z_hop", "filament_z_hop"),
                                       ("machine_start_gcode", ""), ("machine_max_speed_x", ""), ("nozzle_diameter", ""),
                                       ("filament_start_gcode", ""), ("post_process", ""), ("printable_height", ""),
                                       ("use_firmware_retraction", ""), ("filament_diameter", "")])
def test_the_printer_definition_stays_protected(studio, models, key, hint):
    create(studio, models)
    with pytest.raises(studio.ToolError, match=hint or key):
        studio.set_settings("Check", {key: 1})


def test_a_pause_reaches_the_toolpath_once(studio, models, tmp_path):
    create(studio, models, n=1)
    source = tmp_path / "pause.3mf"
    source.write_bytes((studio._pdir("Check") / "project.3mf").read_bytes())
    add(source, **{mf.LAYER_EVENTS: events(PAUSE, {**PAUSE, "top_z": "90"})})
    studio.import_project(str(source), "Magnets")
    studio.auto_arrange("Magnets")
    studio.change_presets("Magnets", process="0.16mm Standard")
    out = studio.slice("Magnets")
    assert out["plates"][0]["pauses"] == 1 and "pause at 90 mm is set in the project, but" in out["notice"]
    with zipfile.ZipFile(out["file"]) as z:
        toolpath = z.read("Metadata/plate_1.gcode").decode()
    assert len(re.findall(r"^M400 U1", toolpath, re.M)) == 1


@pytest.mark.parametrize("count", [1, 2, 3])
def test_a_project_file_can_be_used_as_a_plain_model(studio, models, tmp_path, count):
    create(studio, models, n=2)
    source = tmp_path / "two filaments.3mf"
    source.write_bytes((studio._pdir("Check") / "project.3mf").read_bytes())
    out = studio.new_project("Again", [str(source)], filaments=[PLA, PETG, PLA][:count])
    assert len(out["filaments"]) == count
    assert studio.slice("Again")["plates"][0]["has_toolpath"]


def test_a_saved_printer_preset_stands_for_the_bambu_one(studio, monkeypatch):
    library = studio.lib()
    mine = type(library.get("machine", studio.PRINTER))("Desk X2D", "machine", Path("x"), "user",
                                                       {"inherits": "Bambu Lab X2D 0.6 nozzle"})
    monkeypatch.setitem(library._presets["machine"], "Desk X2D", mine)
    monkeypatch.setattr(studio, "_studio_selection", lambda: {"printer": "Desk X2D"})
    assert studio._defaults("", None, None)[0] == "Bambu Lab X2D 0.6 nozzle"
    assert studio._defaults("Desk X2D", None, None)[0] == "Bambu Lab X2D 0.6 nozzle"
