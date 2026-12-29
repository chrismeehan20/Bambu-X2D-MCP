"""X2D preset safety and real Studio settings regeneration. No printer access."""
import json

import pytest


def test_external_spools_are_unambiguous(monkeypatch):
    from bambu_mcp import server

    status = {"external_spools": {
        "main": dict(type="PLA", name="PLA", color="#FFFFFF"),
        "auxiliary": dict(type="TPU", name="TPU", color="#000000"),
    }}
    monkeypatch.setattr(server, "_status", lambda: status)
    monkeypatch.setattr(server, "_spool_preset", lambda sp, _: (sp["type"], None))
    with pytest.raises(ValueError, match="Ambiguous"):
        server._pick_filaments(["external"], None, None, server.PRINTER)
    with pytest.raises(ValueError, match="feeds"):
        server._pick_filaments(["external_main"], None, ["auxiliary"], server.PRINTER)
    assert server._pick_filaments(["external_auxiliary", "external_main"], None, None, server.PRINTER)[:3] == (
        ["TPU", "PLA"], ["#000000", "#FFFFFF"], [2, 1])


def test_preset_cache_isolation_and_system_precedence(monkeypatch, tmp_path):
    from bambu_mcp import profiles

    machine = "Bambu Lab X2D 0.4 nozzle"
    system, user = tmp_path / "system", tmp_path / "user"
    monkeypatch.setattr(profiles, "SYSTEM_DIR", system)
    monkeypatch.setattr(profiles, "USER_DIR", user)
    for directory, origin in [(system, "system"), (user / "default", "user")]:
        (directory / "machine").mkdir(parents=True)
        (directory / "machine" / "machine.json").write_text(json.dumps({
            "name": machine, "machine_start_gcode": origin, "instantiation": "true"}))
    library = profiles.PresetLibrary(tmp_path / "cache")
    default = library.flattened_path("machine", machine)
    alternate = library.flattened_path("machine", machine, {"notes": "example"})
    assert default != alternate
    assert json.loads(default.read_text())["machine_start_gcode"] == "system"
    assert "notes" not in json.loads(default.read_text())


def test_trusted_machine_material_and_template_checks(srv, monkeypatch, tmp_path, models):
    from bambu_mcp.profiles import PresetError

    monkeypatch.setattr(srv, "WORKSPACE", tmp_path / "projects")
    monkeypatch.setattr(srv, "_studio_selection", lambda: {"printer": "Bambu Lab P1S 0.4 nozzle"})
    srv.new_project("Template", [str(models / "base.stl")])
    s = srv._load("Template").settings
    library = srv.lib()
    assert s["printer_settings_id"] == srv.PRINTER
    library.check_project(s)
    other = library.resolve("machine", "Bambu Lab P1S 0.4 nozzle")
    for key, value in {
        "machine_start_gcode": other["machine_start_gcode"],
        "machine_end_gcode": "; custom",
        "change_filament_gcode": "; custom",
        "filament_start_gcode": ["; custom"],
        "post_process": ["untrusted"],
        "nozzle_diameter": ["0.2", "0.4"],
        "extruder_nozzle_diameter": ["0.2", "0.4"],
        "extruder_printable_area": ["0x0,256x256"] * 2,
        "filament_ids": ["foreign"],
        "filament_self_index": ["2"] * 6,
        "flush_volumes_matrix": [],
    }.items():
        with pytest.raises(PresetError):
            library.check_project({**s, key: value})


def test_regenerated_slots_actually_slice_and_keep_edits(srv, monkeypatch, tmp_path, models):
    monkeypatch.setattr(srv, "WORKSPACE", tmp_path / "projects")
    monkeypatch.setattr(srv, "_studio_selection", lambda: {})
    srv.new_project("Resize", [str(models / "base.stl"), str(models / "knob.stl")],
                    filaments=["Bambu PLA Basic"], colors=["#774422"])
    srv.set_settings("Resize", {"nozzle_temperature": 215}, filament=1)
    srv.change_presets("Resize", filaments=["Bambu PLA Basic", "Bambu PETG HF"], nozzles=["main", "auxiliary"])
    two = srv._load("Resize")
    assert two.settings["filament_colour"][0] == "#774422"
    assert two.settings["nozzle_temperature"][:6] == ["215"] * 6
    assert len(two.settings["flush_volumes_matrix"]) == 8
    srv.set_object_settings("Resize", "knob", {"extruder": 2})
    assert {f["nozzle"] for f in srv.slice("Resize")["plates"][0]["filaments"]} == {"main", "auxiliary"}
    before = two.path.read_bytes()
    with pytest.raises((ValueError, srv.ToolError), match="slot 2"):
        srv.change_presets("Resize", filaments=["Bambu PLA Basic"])
    assert two.path.read_bytes() == before
    srv.set_object_settings("Resize", "knob", {"extruder": 1})
    srv.change_presets("Resize", filaments=["Bambu PLA Basic"])
    assert len(srv.slice("Resize")["plates"][0]["filaments"]) == 1
