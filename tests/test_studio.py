"""Projects and slicing, with the real Bambu Studio command line."""
import json

import pytest


def fn(tool):
    return getattr(tool, "fn", tool)


def loaded(monkeypatch, srv, report, **trays):
    """Pretend the printer has these spools; AMS A feeds the main nozzle."""
    r = report(gcode_state="IDLE")
    a = r["print"]["ams"]["ams"][0]
    a["info"] = "11000103"
    r["print"]["ams"]["ams"] = [a]
    a["tray"][3].update(tray_type="PETG", tray_sub_brands="PETG HF", tray_info_idx="GFG02", tray_color="FFCC00FF")
    monkeypatch.setattr(srv, "_status", lambda: dict(srv.prn.summarize(r), identity_verified=True, model="X2D"))
    return r


def test_x2d_start_gcode_is_used(srv):
    from bambu_mcp.profiles import PresetError
    m = srv.lib().resolve("machine", "Bambu Lab X2D 0.4 nozzle")
    assert "X2D start gcode" in m["machine_start_gcode"]
    assert len(m["change_filament_gcode"]) > 1000 and "include" not in m
    generic = next(iter(srv.lib().generic_start_gcode()))
    with pytest.raises(PresetError):
        srv.lib().check_machine({"name": "x", "machine_start_gcode": generic})


def test_every_x2d_preset_merges(srv):
    lib = srv.lib()
    for nozzle in ("0.2", "0.4", "0.6", "0.8"):
        printer = f"Bambu Lab X2D {nozzle} nozzle"
        lib.resolve("machine", printer)
        fil = [p.name for p in lib.visible("filament", printer) if p.source == "system"]
        proc = [p.name for p in lib.visible("process", printer) if p.source == "system"]
        assert fil and proc
        for f in fil:
            d = lib.resolve("filament", f)
            assert len(d["nozzle_temperature"]) == len(d["filament_extruder_variant"]) > 1, f
        for p in proc:
            assert set(lib.resolve("process", p)["print_extruder_id"]) == {"1", "2"}, p


def test_filament_settings_are_told_apart_from_print_settings(srv, models):
    r = srv.new_project("Keys", [str(models / "base.stl")], filaments=["Bambu PLA Basic", "Bambu PETG HF"])
    proj = srv._load(r["project"])
    lib = srv.lib()
    fil = set().union(*(lib.resolve("filament", p.name) for p in lib.visible("filament", proj.printer)))
    other = set(lib.resolve("process", "0.20mm Standard @BBL X2D")) | set(lib.resolve("machine", proj.printer))
    ignore = {"name", "type", "from", "inherits", "instantiation", "setting_id", "compatible_printers", "description",
              "compatible_prints", "version", "is_custom_defined"}
    in_project = {k for k in proj.settings if isinstance(proj.settings[k], list)} - ignore
    assert not {k for k in (fil - other) & in_project if not proj._is_filament_key(k)}
    assert not {k for k in (other - fil) & in_project if proj._is_filament_key(k)}


def test_two_materials_each_way(srv, models, report, monkeypatch):
    loaded(monkeypatch, srv, report)
    r = srv.new_project("Two", [str(models / "base.stl"), str(models / "knob.stl")], filaments=["A2", "slot 4"])
    assert [f["nozzle"] for f in r["filaments"]] == ["main", "main"]
    assert [f["color"] for f in r["filaments"]] == ["#000000", "#FFCC00"]
    srv.set_object_settings("Two", "knob", {"extruder": 2})
    one = srv.slice("Two")
    assert srv.check_print("Two")["ready"]
    srv.set_filament_nozzles("Two", ["main", "aux"])
    two = srv.slice("Two")
    assert [f["nozzle"] for f in two["plates"][0]["filaments"]] == ["main", "auxiliary"]
    assert two["prime_tower"]["prime_tower_xy_mm"][0] > 20.5
    assert two["plates"][0]["filament_grams"] < one["plates"][0]["filament_grams"]
    chk = srv.check_print("Two")  # the PETG is in an AMS that feeds the main nozzle
    assert not chk["ready"] and "auxiliary nozzle" in chk["problems"][0]


def test_full_size_panel(srv, models):
    r = srv.new_project("Panel", [str(models / "panel.stl")])
    assert r["objects"][0]["center_xy_mm"] == [128.0, 128.0] and r["objects"][0]["fits_on_bed"]
    assert srv.slice("Panel")["plates"][0]["layers"] == 15


def test_parts_off_the_plate_are_never_dropped_silently(srv, models):
    r = srv.new_project("Full", [str(models / "panel.stl"), str(models / "base.stl")])
    assert r["not_on_a_plate"]
    with pytest.raises(Exception, match="Not on any plate"):
        srv.slice("Full")
    srv.remove_object("Full", "base")
    srv.move_object("Full", "panel", x=128, y=128)
    assert srv.slice("Full")["plates"][0]["objects"] == ["panel.stl"]


def test_convert_from_another_printer(srv, models):
    from bambu_mcp import slicer
    from bambu_mcp.threemf import Project
    lib, p1s = srv.lib(), "Bambu Lab P1S 0.4 nozzle"
    src = models / "p1s.3mf"
    slicer.create_project([models / "base.stl"], lib.flattened_path("machine", p1s),
                          lib.flattened_path("process", "0.20mm Standard @BBL X1C"),
                          [lib.flattened_path("filament", lib.find("filament", "Bambu PLA Matte", p1s))], src,
                          colors=["#FF0000"])
    q = Project(src)
    q.set_setting("wall_loops", 5)
    q.set_setting("outer_wall_speed", 77)
    q.save()
    assert "P1S" in srv.import_project(str(src), "Conv")["warning"]
    with pytest.raises(Exception, match="change_presets"):
        srv.slice("Conv")
    r = srv.change_presets("Conv")
    assert r["presets"]["filaments"] == ["Bambu PLA Matte @BBL X2D 0.4 nozzle"]
    assert r["kept_settings"] == ["wall_loops"] and "outer_wall_speed" in r["notes"][0]
    assert srv.slice("Conv")["plates"][0]["objects"] == ["base.stl"]


def test_settings_per_nozzle_and_filament(srv, models):
    srv.new_project("Set", [str(models / "base.stl")], filaments=["Bambu PLA Basic", "Bambu PETG HF"])
    srv.set_settings("Set", {"outer_wall_speed": 111, "enable_support": True})
    srv.set_settings("Set", {"nozzle_temperature": 238}, filament=2)
    s = srv.get_settings("Set", ["outer_wall_speed", "nozzle_temperature", "enable_support"])
    assert s["outer_wall_speed"] == ["111"] * 3 + ["50"] * 3
    assert s["nozzle_temperature"] == ["220"] * 6 + ["238"] * 6 and s["enable_support"] == "1"
    r = srv.change_presets("Set", process="0.16mm Standard")
    assert "nozzle_temperature (filament 2)" in r["kept_settings"]
    assert srv.get_settings("Set", ["nozzle_temperature"])["nozzle_temperature"][6:] == ["238"] * 6
    with pytest.raises(Exception, match="Cool Plate"):
        srv.set_settings("Set", {"curr_bed_type": "Cool Plate"})


def test_undo_goes_back_one_step(srv, models):
    srv.new_project("Undo", [str(models / "base.stl")])
    before = json.dumps(srv.project_summary("Undo"), sort_keys=True)
    srv.move_object("Undo", "base", x=60, y=60)
    srv.undo("Undo")
    assert json.dumps(srv.project_summary("Undo"), sort_keys=True) == before


@pytest.mark.parametrize("size", ["0.2", "0.6", "0.8"])
def test_other_nozzle_sizes_slice(srv, models, size):
    r = srv.new_project(f"Size {size}", [str(models / "base.stl")], printer=f"Bambu Lab X2D {size} nozzle")
    assert srv.slice(r["project"])["plates"][0]["filaments"][0]["nozzle_mm"].startswith(size)


def test_support_on_the_other_nozzle(srv, models):
    import trimesh
    t = trimesh.util.concatenate([trimesh.creation.box((10, 10, 20)),
                                  trimesh.creation.box((40, 10, 4)).apply_translation((0, 0, 12))])
    t.export(models / "tee.stl")
    srv.new_project("Tee", [str(models / "tee.stl")], filaments=["Bambu PLA Basic", "Bambu PETG HF"],
                    colors=["#112233", "#FFCC00"], nozzles=["main", "auxiliary"])
    srv.set_settings("Tee", {"enable_support": 1, "support_type": "normal(auto)", "support_filament": 2,
                             "support_interface_filament": 2})
    p = srv.slice("Tee")["plates"][0]
    assert p["supports_generated"] and [f["nozzle"] for f in p["filaments"]] == ["main", "auxiliary"]
