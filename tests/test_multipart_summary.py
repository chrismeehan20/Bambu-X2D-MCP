"""Offline checks for 3MF assemblies with a different material on the lettering."""
from xml.etree import ElementTree as ET

import pytest

from bambu_mcp import threemf as mf
from test_x2d_regressions import api, make_project


def assembly(api, x=10, slot=2):
    p = make_project(api)
    p.settings["filament_settings_id"].append("Bambu PLA Matte")
    p.settings["filament_colour"] = ["#FFFFFF", "#000000"]
    p.set_filament_nozzles([1, 1])
    ms = p._ms_object("1")
    body = ms.find("part")
    ET.SubElement(body, "metadata", key="name", value="Body")
    p.add_part_mesh("1", mf.box_mesh((5, 5, 5)), mf.translate(-50, 120, 5), "support_blocker", "Blocker")
    pid = p.add_part_mesh("1", mf.box_mesh((2, 2, .32)), mf.translate(x, 120, .16), "normal_part", "H inlay")
    letter = ms.find(f"part[@id='{pid}']")
    ET.SubElement(letter, "metadata", key="extruder", value=str(slot))
    # Metadata and component order can differ in real imports.
    ms.remove(body)
    ms.append(body)
    return p


def test_two_colors_on_one_nozzle_survive_import_and_summary(api):
    p = assembly(api)
    p.save()
    row = api.import_project(str(p.path), "Caps")["objects"][0]
    assert row["filament_slot"] == 1 and row["nozzle"] == "main"
    assert [(part["name"], part["filament_slot"], part["nozzle"]) for part in row["parts"]] == [
        ("Body", 1, "main"), ("H inlay", 2, "main")]
    assert [part["name"] for part in row["modifiers"]] == ["Blocker"]
    assert row["nozzle_reach_verified"] and row["bbox_min"][0] == 5
    assert row == api.project_summary("Caps")["objects"][0]
    assert row == api._object_report(api._load("Caps"), "1")


@pytest.mark.parametrize("x, fits", [(10, False), (22, True)])
def test_checks_the_inlay_on_its_own_nozzle(api, x, fits):
    p = assembly(api, x=x)
    p._write_map(1, "Manual", [1, 2])
    row = api._object_report(p, "1")
    body, letter = row["parts"]
    assert body["nozzle"] == "main" and body["nozzle_reach_verified"]
    assert letter["nozzle"] == "auxiliary"
    assert letter["nozzle_reach_verified"] is row["nozzle_reach_verified"] is fits
    assert letter["fits_on_bed"] is row["fits_on_bed"] is fits


def test_inherited_and_automatic_assignments(api):
    p = assembly(api, slot=0)
    p.set_object_setting("1", "extruder", 2)
    p._write_map(1, "Auto For Flush", [1, 2])
    row = api._object_report(p, "1")
    for part in [row, *row["parts"]]:
        assert part["filament_slot"] == 2 and part["nozzle"] == "slicer decides"
        assert part["fits_on_bed"] and not part["nozzle_reach_verified"]


def test_unmapped_inlay_does_not_claim_main_nozzle_reach(api):
    row = api._object_report(assembly(api, slot=3), "1")
    letter = row["parts"][1]
    assert letter["filament_slot"] == 3 and letter["nozzle"] is None
    assert not letter["nozzle_reach_verified"] and not row["nozzle_reach_verified"]
