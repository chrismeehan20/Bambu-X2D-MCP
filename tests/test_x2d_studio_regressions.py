"""Run inside the fork's tests/ directory, using its srv and models fixtures.

These integration cases use Bambu Studio's CLI on disposable models. They stub
printer status and never operate the Studio UI or communicate with a printer.
"""
import pytest


PLA = "Bambu PLA Basic"
PETG = "Bambu PETG HF"
COLORS = ["#000000", "#FFCC00"]


@pytest.fixture
def studio(srv, tmp_path, monkeypatch):
    workspace = tmp_path / "projects"
    workspace.mkdir()
    monkeypatch.setattr(srv, "WORKSPACE", workspace)
    monkeypatch.setattr(srv, "CONFIG", tmp_path / "config.json")
    monkeypatch.setattr(srv, "_studio_selection", lambda: {})
    monkeypatch.setattr(srv, "_status", lambda: pytest.fail("Unexpected status request"))
    monkeypatch.setattr(srv, "_printer_conn", lambda: pytest.fail("Unexpected printer request"))
    monkeypatch.setattr(srv.slicer, "open_in_studio", lambda *_: pytest.fail("Unexpected GUI call"))
    return srv


def create(studio, models, n=2):
    return studio.new_project(
        "Check", [str(models / "base.stl")], printer=studio.PRINTER,
        process="0.20mm Standard @BBL X2D", filaments=[PLA, PETG][:n],
        colors=COLORS[:n], nozzles=["main", "auxiliary"][:n],
        plate_type="Textured PEI Plate",
    )


def test_adding_a_second_filament_to_a_single_material_project(studio, models):
    create(studio, models, n=1)
    studio.change_presets("Check", filaments=[PLA, PETG], colors=COLORS, nozzles=["main", "auxiliary"])
    rows = studio.project_summary("Check")["filaments"]
    assert [r["color"] for r in rows] == COLORS
    assert [r["nozzle"] for r in rows] == ["main", "auxiliary"]


def test_removing_an_unused_second_filament(studio, models):
    create(studio, models)
    studio.change_presets("Check", filaments=[PLA], colors=COLORS[:1], nozzles=["main"])
    rows = studio.project_summary("Check")["filaments"]
    assert len(rows) == 1
    assert rows[0]["nozzle"] == "main"


def test_changing_layer_height_preserves_automatic_nozzle_choice(studio, models):
    create(studio, models)
    studio.set_filament_nozzles("Check", ["auto"])
    before = studio.get_settings("Check", ["filament_map_mode"])
    assert before["filament_map_mode"].startswith("Auto")
    studio.change_presets("Check", process="0.16mm Standard")
    assert studio.get_settings("Check", ["filament_map_mode"]) == before


def test_replacing_one_material_preserves_the_other_slots_nozzle(studio, models):
    create(studio, models)
    studio.change_presets("Check", filaments=["Bambu PLA Matte", PETG], colors=COLORS)
    rows = studio.project_summary("Check")["filaments"]
    assert rows[1]["nozzle"] == "auxiliary"


def test_undo_does_not_approve_a_real_slice_for_the_wrong_nozzle(studio, models, report, monkeypatch):
    studio.new_project(
        "Check", [str(models / "base.stl"), str(models / "knob.stl")],
        printer=studio.PRINTER, process="0.20mm Standard @BBL X2D",
        filaments=[PLA, PETG], colors=COLORS, nozzles=["main", "main"],
        plate_type="Textured PEI Plate",
    )
    studio.set_object_settings("Check", "knob", {"extruder": 2})
    studio.slice("Check")  # Let the slicer arrange the prime tower first.
    studio.set_filament_nozzles("Check", ["main", "auxiliary"])
    studio.slice("Check")
    live = report(gcode_state="IDLE")
    unit = live["print"]["ams"]["ams"][0]
    live["print"]["ams"]["ams"] = [unit]
    unit["tray"][3].update(tray_type="PETG", tray_sub_brands="PETG HF",
                            tray_info_idx="GFG02", tray_color="FFCC00FF")
    monkeypatch.setattr(studio, "_status", lambda: dict(studio.prn.summarize(live), identity_verified=True, model="X2D"))
    assert studio.check_print("Check")["ready"]
    studio.undo("Check")
    assert studio.project_summary("Check")["filaments"][1]["nozzle"] == "main"
    try:
        result = studio.check_print("Check")
    except (studio.ToolError, ValueError, RuntimeError, FileNotFoundError) as exc:
        assert any(word in str(exc).lower() for word in ("slic", "stale", "changed", "outdated"))
        return
    assert not result["ready"] or result["filaments"][1]["nozzle"] == "main"
