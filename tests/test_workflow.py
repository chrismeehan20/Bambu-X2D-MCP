"""Real Studio CLI regression for the multi-step editing and slicing path."""
import pytest


def test_add_arrange_orient_subset_then_slice(srv, models, monkeypatch, tmp_path):
    monkeypatch.setattr(srv, "WORKSPACE", tmp_path / "projects")
    monkeypatch.setattr(srv, "CONFIG", tmp_path / "config.json")
    monkeypatch.setattr(srv, "_studio_selection", lambda: {})
    monkeypatch.setattr(srv, "_status", lambda: pytest.fail("Unexpected printer contact"))
    monkeypatch.setattr(srv.slicer, "open_in_studio", lambda *_: pytest.fail("Unexpected GUI call"))
    name = "Assembly"
    srv.new_project(name, [str(models / "base.stl")], printer=srv.PRINTER,
                    filaments=["Bambu PLA Basic", "Bambu PETG HF"], colors=["#111111", "#FFCC00"],
                    nozzles=["main", "auxiliary"], plate_type="Textured PEI Plate")
    added = srv.add_models(name, [str(models / "knob.stl")], auto_arrange=True)
    assert added["added"] == 1
    assert {o["name"] for o in added["objects"]} == {"base.stl", "knob.stl"}
    srv.set_object_settings(name, "knob", {"extruder": 2})
    arranged = srv.auto_orient(name, objects=["knob"], then_arrange=True)
    rows = {o["name"]: o for o in arranged["objects"]}
    assert rows["base.stl"]["size_xyz_mm"][2] == pytest.approx(10)
    assert rows["knob.stl"]["nozzle"] == "auxiliary"
    assert all(o["fits_on_bed"] for o in rows.values())
    result = srv.slice(name)
    plate, = result["plates"]
    assert plate["has_toolpath"]
    assert set(plate["objects"]) == {"base.stl", "knob.stl"}
    assert {f["slot"]: f["nozzle"] for f in plate["filaments"]} == {1: "main", 2: "auxiliary"}


def test_health_proves_undocumented_colour_flag(srv, monkeypatch, tmp_path):
    monkeypatch.setattr(srv.slicer, "missing_cli_flags", lambda: ["--filament-colour"])
    def unpaired(_):
        raise srv.connection.ConfigurationError("unpaired")

    monkeypatch.setattr(srv.connection, "status", unpaired)
    check = srv.health.run(tmp_path / "config.json", tmp_path)
    assert check["capabilities"]["local_slicer"] == "ok"
    assert check["capabilities"]["printer_status"] == "warn"
    assert check["overall"] == "warn"


def test_select_one_plate_then_slice_both(srv, models, monkeypatch, tmp_path):
    from copy import deepcopy
    from bambu_mcp.threemf import translate

    monkeypatch.setattr(srv, "WORKSPACE", tmp_path / "projects")
    monkeypatch.setattr(srv, "CONFIG", tmp_path / "config.json")
    monkeypatch.setattr(srv, "_studio_selection", lambda: {})
    srv.new_project("Pair", [str(models / "base.stl"), str(models / "knob.stl")],
                    printer=srv.PRINTER, filaments=["Bambu PLA Basic"], nozzles=["main"])
    p = srv._load("Pair")
    first = p._plates()[1]
    second = deepcopy(first)
    second.find("metadata[@key='plater_id']").set("value", "2")
    first.remove(first.findall("model_instance")[1])
    second.remove(second.findall("model_instance")[0])
    p.msettings.insert(list(p.msettings).index(first) + 1, second)
    obj = next(o for o in p.objects() if o.plate == 2)
    x, y = p.plate_origin(2)
    p.apply_world(obj.id, translate(x, y, 0))
    p._write_map(2, "Manual", [2])
    p.save()
    single = srv.slice("Pair", plate=2)
    assert len(single["plates"]) == 1
    assert single["plates"][0]["plate"] == 2
    assert single["plates"][0]["filaments"][0]["nozzle"] == "auxiliary"
    with pytest.raises(srv.ToolError, match="Plate 1"):
        srv.sliced_thumbnail("Pair", 1)
    both = srv.slice("Pair", plate=0)
    assert {row["plate"]: row["filaments"][0]["nozzle"] for row in both["plates"]} == {1: "main", 2: "auxiliary"}
    assert both["revision"] != single["revision"]
