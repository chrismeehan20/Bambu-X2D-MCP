"""3MF round trips and archive guards. No slicer, UI or printer required."""

from types import SimpleNamespace
from xml.etree import ElementTree as ET
import json
import zipfile

import numpy as np
import pytest

from bambu_mcp import threemf as mf
from test_x2d_regressions import make_project


@pytest.fixture
def project(tmp_path):
    return make_project(SimpleNamespace(WORKSPACE=tmp_path), explicit_end_tags=True)


@pytest.mark.parametrize("name, data", [
    ("Metadata/custom_gcode_per_layer.xml", b'<custom_gcodes_per_layer><plate><plate_info id="1"/>'
                                            b'<layer top_z="4" type="4" extruder="1" extra="' + b"M104 S300&#10;" * 300 +
                                            b'"/></plate></custom_gcodes_per_layer>'),
    ("../model.3mf", b""),
    ("metadata/PROJECT_SETTINGS.config", b"{}"),
    ("test.xml", b'<!DOCTYPE item><item/>'),
])
def test_raw_and_editable_import_share_archive_checks(project, name, data):
    with zipfile.ZipFile(project.path, "a") as f:
        f.writestr(name, data)
    for load in (mf.Project.check_archive, mf.Project):
        with pytest.raises(ValueError):
            load(project.path)


def test_archive_expansion_bound_applies_before_reading(project, monkeypatch):
    monkeypatch.setattr(mf, "_MAX_PROJECT", project.path.stat().st_size + 1000)
    with zipfile.ZipFile(project.path, "a", zipfile.ZIP_DEFLATED) as f:
        f.writestr("large.txt", b" " * 32000)
    monkeypatch.setattr(zipfile.ZipFile, "read", lambda *_: pytest.fail("Read before validating sizes"))
    with pytest.raises(ValueError, match="unpacked"):
        mf.Project(project.path)


@pytest.mark.parametrize("scope", ["object", "project"])
def test_custom_scripts_rejected_before_opening_in_studio(project, scope):
    if scope == "object":
        ET.SubElement(project.msettings.find("object"), "metadata", key="machine_start_gcode", value="changed")
        project.files[mf.MODEL_SETTINGS] = ET.tostring(project.msettings)
    else:
        project.settings["post_process"] = ["custom"]
        project.files[mf.PROJECT_SETTINGS] = json.dumps(project.settings)
    with zipfile.ZipFile(project.path, "w") as z:
        for key, data in project.files.items():
            z.writestr(key, data)
    with pytest.raises(ValueError, match="script"):
        mf.Project.check_archive(project.path)


def test_saving_removes_old_preview_and_relationship(project):
    name = "Metadata/plate_1.png"
    project.files[name] = b"old layout"
    project.files["_rels/.rels"] = (
        f'<Relationships xmlns="{mf.NS_REL}"><Relationship Target="/{name}"/>'
        f'<Relationship Target="/{mf.MODEL}"/></Relationships>'
    ).encode()
    ET.SubElement(project.msettings.find("plate"), "metadata", key="thumbnail_file", value=name)
    project.save()
    current = mf.Project(project.path)
    assert name not in current.files
    assert [r.get("Target") for r in ET.fromstring(current.files["_rels/.rels"])] == ["/" + mf.MODEL]
    assert name not in str(current.files[mf.MODEL_SETTINGS])


def test_per_plate_modes_survive_slot_changes(project):
    project._write_map(1, "Auto For Flush", [1])
    changed = mf.Project(project.path)
    changed.settings["filament_settings_id"].append("PETG")
    changed.restore_nozzle_maps(project)
    changed.save()
    changed = mf.Project(changed.path)
    assert changed.auto_nozzles(1)
    assert not changed.auto_nozzles(2)
    assert changed.filament_nozzles(2) == [2, 1]
    changed.restore_nozzle_maps(project, overrides={2: 2})
    assert not changed.auto_nozzles(1)
    assert changed.filament_nozzles(1) == [1, 2]
    assert changed.filament_nozzles(2) == [2, 2]


def test_invalid_scopes_never_fall_back_to_both_nozzles(project):
    project.settings["outer_wall_speed"] = ["50"] * 2
    project.settings["machine_max_speed_e"] = ["30"] * 6 + ["120"] * 6
    project.settings["nozzle_temperature"] = ["220"] * 6
    for key, val in [("outer_wall_speed", 300), ("machine_max_speed_e", 40),
                     ("nozzle_temperature", 245), ("wall_loops", 3), ("outer_wall_speed", [1, 2])]:
        old = project.settings[key]
        with pytest.raises(ValueError):
            project.set_setting(key, val, nozzle=mf.MAIN)
        assert old == project.settings[key]
    project.set_setting("wall_loops", 4)
    assert project.settings["wall_loops"] == "4"


def test_preserve_topology_and_other_part_after_paint(project):
    member = "3D/Objects/object_1.model"
    before = mf.parse_meshes(project.files[member])
    assert project.paint_supports("1", lambda tri, normals: normals[:, 2] > 0.5, "block") == 2
    project.save()
    project = mf.Project(project.path)
    assert project.painted_counts(project.find("1"))["blocked"] == 2
    assert project.painted_counts(project.find("2"))["blocked"] == 0
    after = mf.parse_meshes(project.files[member])
    assert before.keys() == after.keys()
    for key in after:
        np.testing.assert_array_equal(before[key].vertices, after[key].vertices)
        np.testing.assert_array_equal(before[key].triangles, after[key].triangles)


def test_duplicate_names_require_an_id_and_keep_other_object(project):
    project.rename("2", "Part1")
    with pytest.raises(KeyError, match="several"):
        project.find("Part1")
    project.remove("1")
    assert project.find("2").plate == 2
    assert project.bbox(project.find("2"))[0][0] == pytest.approx(312.2)


def test_failed_save_preserves_original_and_cleans_only_its_own_temp(project, monkeypatch):
    before = project.path.read_bytes()
    elsewhere = project.path.with_suffix(".3mf.tmp")
    elsewhere.write_bytes(b"other client")
    project.set_setting("wall_loops", 6)

    def interrupted(*args, **kwargs):
        raise OSError("out of space")

    monkeypatch.setattr(zipfile.ZipFile, "writestr", interrupted)
    with pytest.raises(OSError):
        project.save()
    assert project.path.read_bytes() == before
    assert not list(project.path.parent.glob(".project-*.3mf"))
    assert elsewhere.read_bytes() == b"other client"
