"""Offline synthetic preflight and project regression cases.

The archives are deliberately small. These tests exercise the project and tool
functions directly. They never start Studio, connect to a printer, or send G-code.
Each test uses a temporary workspace and its own synthetic project.
"""

import json
import zipfile
from xml.etree import ElementTree as ET

import numpy as np
import pytest

from bambu_mcp import threemf as mf


@pytest.fixture
def api(tmp_path, monkeypatch):
    monkeypatch.setenv("BAMBU_MCP_HOME", str(tmp_path))
    from bambu_mcp import server

    monkeypatch.setattr(server, "WORKSPACE", tmp_path / "projects")
    monkeypatch.setattr(server, "CACHE", tmp_path / "cache")
    monkeypatch.setattr(server, "CONFIG", tmp_path / "config.json")
    server.CONFIG.write_text(json.dumps({"allow_gui": True, "export_dir": str(tmp_path)}))
    monkeypatch.setattr(server, "_status", lambda: pytest.fail("Unexpected printer call"))
    monkeypatch.setattr(server.slicer, "open_in_studio", lambda *_: pytest.fail("Unexpected GUI call"))
    monkeypatch.setattr(server.slicer, "run_cli", lambda *_a, **_kw: pytest.fail("Unexpected slicer call"))
    return server


def make_project(api, *, linked=False, explicit_end_tags=False):
    """Two 10 mm cubes on different plates, each centred at local X = 10 mm."""
    path = api.WORKSPACE / "Sample" / "project.3mf"
    path.parent.mkdir(parents=True)
    model = ET.Element(mf.C + "model")
    resources = ET.SubElement(model, mf.C + "resources")
    build = ET.SubElement(model, mf.C + "build")
    config = ET.Element("config")
    mesh_path = "3D/Objects/object_1.model"
    mesh_file = ET.Element(mf.C + "model")
    meshes = ET.SubElement(mesh_file, mf.C + "resources")
    box = mf.box_mesh((10, 10, 10))

    def metadata(parent, **values):
        for key, value in values.items():
            ET.SubElement(parent, "metadata", key=key, value=str(value))

    for plate_no, x in [(1, 10), (2, 317.2)]:
        obj_id = "1" if linked else str(plate_no)
        part_id = str(10 + int(obj_id))
        if not linked or plate_no == 1:
            obj = ET.SubElement(resources, mf.C + "object", id=obj_id, type="model")
            components = ET.SubElement(obj, mf.C + "components")
            ET.SubElement(components, mf.C + "component",
                          {mf.P + "path": "/" + mesh_path, "objectid": part_id})
            obj_meta = ET.SubElement(config, "object", id=obj_id)
            metadata(obj_meta, name=f"Part{obj_id}", extruder=1)
            ET.SubElement(obj_meta, "part", id=part_id, subtype="normal_part")
            part = ET.SubElement(meshes, mf.C + "object", id=part_id, type="model")
            mesh = ET.SubElement(part, mf.C + "mesh")
            verts = ET.SubElement(mesh, mf.C + "vertices")
            tris = ET.SubElement(mesh, mf.C + "triangles")
            for a, b, c in box.vertices:
                ET.SubElement(verts, mf.C + "vertex", x=str(a), y=str(b), z=str(c))
            for a, b, c in box.triangles:
                ET.SubElement(tris, mf.C + "triangle", v1=str(a), v2=str(b), v3=str(c))
        transform = mf.format_transform(mf.translate(x, 120, 5))
        ET.SubElement(build, mf.C + "item", objectid=obj_id, transform=transform)
        plate = ET.SubElement(config, "plate")
        metadata(plate, plater_id=plate_no, filament_map_mode="Manual", filament_maps=plate_no)
        instance = ET.SubElement(plate, "model_instance")
        metadata(instance, object_id=obj_id, instance_id=plate_no - 1 if linked else 0, identify_id=plate_no)

    settings = {
        "printer_settings_id": "Bambu Lab X2D 0.4 nozzle",
        "nozzle_diameter": ["0.4", "0.4"],
        "printer_extruder_id": ["1"] * 3 + ["2"] * 3,
        "print_extruder_id": ["1"] * 3 + ["2"] * 3,
        "extruder_printable_area": ["0x0,256x0,256x256,0x256", "20.5x0,256x0,256x256,20.5x256"],
        "extruder_printable_height": ["261", "256"],
        "filament_settings_id": ["Bambu PLA Basic"],
        "filament_map": ["1"],
        "filament_map_mode": "Manual",
        "enable_support": "1",
        "support_type": "normal(auto)",
        "wall_loops": "2",
    }
    config[:] = config.findall("object") + config.findall("plate")
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr(mf.MODEL, ET.tostring(model))
        archive.writestr(mesh_path, ET.tostring(mesh_file, short_empty_elements=not explicit_end_tags))
        archive.writestr(mf.MODEL_SETTINGS, ET.tostring(config))
        archive.writestr(mf.PROJECT_SETTINGS, json.dumps(settings))
    return mf.Project(path)


# The least that counts as a whole print: every layer that the header promises, something printed, and the end marker.
TOOLPATH = """; total layer number: 2
; CHANGE_LAYER
; Z_HEIGHT: 5
G1 X1 E1
; CHANGE_LAYER
; Z_HEIGHT: 10
G1 X2 E1
; EXECUTABLE_BLOCK_END
"""


def record_slice(project):
    """Stand in for a successful slice of this particular project revision."""
    out = project.path.parent / "sliced" / "Sample.gcode.3mf"
    out.parent.mkdir()
    with zipfile.ZipFile(out, "w") as archive:
        archive.writestr("Metadata/slice_info.config", """<config><plate>
            <metadata key="index" value="1"/>
            <metadata key="prediction" value="120"/>
            <metadata key="weight" value="3"/>
            <object name="Part1"/>
            <nozzle id="1" extruder_id="1"/>
            <filament id="1" type="PLA" color="#FFFFFF" group_id="1"
                      used_g="3" nozzle_diameter="0.4" volume_type="Standard"/>
            </plate></config>""")
        archive.writestr("Metadata/plate_1.gcode", TOOLPATH)
    from bambu_mcp import workspace
    return workspace.publish_slice(project.path.parent, workspace.digest(project.path), out, [1])


def test_undo_cannot_approve_a_slice_of_the_reverted_edit(api, monkeypatch):
    project = make_project(api)
    api.set_settings("Sample", {"wall_loops": 6})
    record_slice(project)
    api.undo("Sample")
    assert api._load("Sample").settings["wall_loops"] == "2"
    # Keep the status source fake even if check_print misses the stale file.
    monkeypatch.setattr(api, "_status", lambda: {
        "state": "IDLE", "model": "X2D", "identity_verified": True, "errors": {"print_error": 0, "hms": []},
        "nozzles": {"main": {"diameter_mm": 0.4, "flow": "Standard"}},
        "ams": [{"feeds_nozzle": "main", "trays": [
            {"slot": "A1", "type": "PLA", "name": "PLA Basic", "color": "#FFFFFF", "remaining_grams": 900}
        ]}],
    })
    with pytest.raises((api.ToolError, RuntimeError, FileNotFoundError, ValueError),
                       match="(?i)slic|stale|changed|outdated"):
        api.check_print("Sample")


def test_export_refuses_an_old_slice_after_an_edit(api, tmp_path):
    project = make_project(api)
    record_slice(project)
    api.set_settings("Sample", {"wall_loops": 6})
    destination = tmp_path / "export.gcode.3mf"
    with pytest.raises((api.ToolError, RuntimeError, FileNotFoundError, ValueError),
                       match="(?i)slic|stale|changed|outdated"):
        api.export_project("Sample", str(destination), sliced=True)
    assert not destination.exists()


def test_zero_undo_keeps_the_project_and_all_history(api):
    project = make_project(api)
    api.set_settings("Sample", {"wall_loops": 6})
    api.set_settings("Sample", {"wall_loops": 7})
    original = project.path.read_bytes()
    history = project.path.parent / "history"
    snapshots = sorted(history.glob("*.3mf"))
    assert len(snapshots) == 2
    try:
        api.undo("Sample", steps=0)
    except (ValueError, api.ToolError):
        pass
    assert project.path.read_bytes() == original
    assert sorted(history.glob("*.3mf")) == snapshots


def test_plate_2_uses_its_own_nozzle_map_and_reach(api):
    make_project(api)
    row = next(o for o in api.project_summary("Sample")["objects"] if o["plate"] == 2)
    assert row["bbox_min"][0] == 5
    assert row["nozzle"] == "auxiliary"
    assert not row["fits_on_bed"]


def test_linked_instances_do_not_inherit_the_last_plate(api):
    project = make_project(api, linked=True)
    assert [obj.plate for obj in project.objects()] == [1, 2]


def test_removing_a_linked_instance_leaves_no_dangling_reference(api):
    project = make_project(api, linked=True)
    try:
        project.remove("1")
    except (ValueError, KeyError):
        pass  # Rejecting an ambiguous selection before mutation is also safe.
    refs = {item.get("objectid") for item in project._items()}
    resources = {obj.get("id") for obj in project._resources().findall(mf.C + "object")}
    assert refs <= resources


@pytest.mark.parametrize("face,normal", [
    ("left", [-1, 0, 0]), ("right", [1, 0, 0]),
    ("front", [0, -1, 0]), ("back", [0, 1, 0]),
])
def test_lay_flat_points_the_requested_face_down(api, face, normal):
    make_project(api)
    api.lay_flat("Sample", "1", face)
    transform = api._load("Sample").find("1").item_transform
    np.testing.assert_allclose(transform[:3, :3] @ normal, [0, 0, -1], atol=1e-6)


def test_no_painted_faces_keeps_automatic_supports(api):
    make_project(api)
    result = api.paint_supports("Sample", "1", mode="enforce", z_min=100)
    assert result["faces_changed"] == 0
    assert api._load("Sample").settings["support_type"] == "normal(auto)"


def test_paint_preserves_triangles_with_explicit_closing_tags(api):
    project = make_project(api, explicit_end_tags=True)
    mesh = "3D/Objects/object_1.model"
    tag = mf.C + "triangle"
    count = len(list(ET.fromstring(project.files[mesh]).iter(tag)))
    assert count == 24
    try:
        project.paint_supports("1", lambda tri, normals: np.ones(len(tri), dtype=bool), "block")
    except ValueError:
        pass  # It is safe to reject an unsupported XML form before mutation.
    assert len(list(ET.fromstring(project.files[mesh]).iter(tag))) == count


def test_main_only_setting_cannot_change_the_auxiliary_nozzle(api):
    project = make_project(api)
    try:
        project.set_setting("nozzle_diameter", 0.6, nozzle=mf.MAIN)
    except (ValueError, KeyError):
        pass  # Blocking machine geometry edits is another valid result.
    assert project.settings["nozzle_diameter"][1] == "0.4"


def idle_status():
    return {
        "state": "IDLE", "model": "X2D", "identity_verified": True, "errors": {"print_error": None, "hms": []},
        "nozzles": {side: {"diameter_mm": 0.4, "flow": "Standard"} for side in ("main", "auxiliary")},
        "ams": [{"feeds_nozzle": "main", "trays": [
            {"slot": "A1", "type": "PLA", "name": "PLA Basic", "color": "#FFFFFF",
             "filament_id": "GFA00", "remaining_grams": 50}
        ]}],
    }


@pytest.fixture
def checked(api, monkeypatch):
    """Prepare an idle printer and a matching 3 g job as the positive control."""
    path = record_slice(make_project(api))
    status = idle_status()
    monkeypatch.setattr(api, "_status", lambda: status)
    return path, status


def test_idle_with_matching_spool_is_a_positive_control(api, checked):
    assert api.check_print("Sample")["ready"]


@pytest.mark.parametrize("case", ["unknown state", "missing nozzle", "missing hotend data", "short spool"])
def test_preflight_refuses_inconclusive_or_short_supply(api, checked, case):
    _, status = checked
    if case == "unknown state":
        status["state"] = "UNKNOWN"
    elif case == "missing nozzle":
        del status["nozzles"]["main"]
    elif case == "missing hotend data":
        status["nozzles"]["main"] = {"diameter_mm": None, "flow": None}
    else:
        status["ams"][0]["trays"][0]["remaining_grams"] = 2
    assert api.check_print("Sample")["ready"] is False


def test_distinct_colors_cannot_share_one_short_spool(api, checked, monkeypatch):
    path, _ = checked
    summary = api.slicer.summarize_sliced(path)
    plate = summary["plates"][0]
    first = plate["filaments"][0]
    first["grams"] = 30
    plate["filaments"].append({**first, "slot": 2, "color": "#000000"})
    plate["filament_grams"] = 60
    monkeypatch.setattr(api.slicer, "summarize_sliced", lambda *_: summary)
    assert api.check_print("Sample")["ready"] is False


def test_no_toolpath_cannot_be_ready(api, checked):
    path, _ = checked
    with zipfile.ZipFile(path) as z:
        meta = z.read("Metadata/slice_info.config")
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("Metadata/slice_info.config", meta)
    try:
        result = api.check_print("Sample")
    except (ValueError, RuntimeError, api.ToolError, FileNotFoundError):
        return
    assert result["ready"] is False


def test_blocked_window_reports_prompt_instead_of_raising_key_error(api, checked, monkeypatch):
    monkeypatch.setattr(api.slicer, "open_in_studio", lambda _: ("blocked", "modal:save changes"))
    result = api.open_in_bambu_studio("Sample")
    assert result["status"] in {"blocked", "needs_answer"}
    assert result["message"] and "press print" not in result["message"].lower()


def test_edited_import_does_not_export_original_embedded_gcode(api, tmp_path):
    project = make_project(api)
    with zipfile.ZipFile(project.path, "a") as archive:
        archive.writestr("Metadata/plate_1.gcode", "; old slice\n")
        archive.writestr("Metadata/plate_1.gcode.md5", "old digest")
    source = tmp_path / "pre-sliced.gcode.3mf"
    source.write_bytes(project.path.read_bytes())
    assert any("old slice" in note for note in api.import_project(str(source), "Editable")["notes"])
    api.set_settings("Editable", {"wall_loops": 4})
    dest = tmp_path / "edited.3mf"
    api.export_project("Editable", str(dest))
    with zipfile.ZipFile(dest) as z:
        assert "Metadata/plate_1.gcode" not in z.namelist()
        assert "Metadata/plate_1.gcode.md5" not in z.namelist()


def test_failed_import_releases_the_name(api, tmp_path):
    damaged = tmp_path / "damaged.3mf"
    damaged.write_bytes(b"not a 3mf")
    with pytest.raises((api.ToolError, zipfile.BadZipFile, ValueError)):
        api.import_project(str(damaged), "Retry")
    assert not (api.WORKSPACE / "Retry" / "project.3mf").exists()


def test_failed_creation_preserves_preexisting_files(api, tmp_path, monkeypatch):
    saved = api.WORKSPACE / "Existing" / "notes.txt"
    saved.parent.mkdir(parents=True)
    saved.write_text("existing data")
    model = tmp_path / "new.stl"
    model.touch()
    monkeypatch.setattr(api, "_defaults", lambda *_: (api.PRINTER, "process", ["PLA"]))
    monkeypatch.setattr(api, "_pick_filaments", lambda *_: (["PLA"], ["#FFFFFF"], [1], []))
    monkeypatch.setattr(api, "_preset_files", lambda *_: (None, None, []))

    def fail(*args, **kwargs):
        raise ValueError("Failed to build temporary project")

    monkeypatch.setattr(api.slicer, "create_project", fail)
    with pytest.raises((api.ToolError, FileExistsError, ValueError)):
        api.new_project("Existing", [str(model)])
    assert saved.exists() and saved.read_text() == "existing data"


def test_exact_preset_names_must_respect_compatibility(tmp_path, monkeypatch):
    from bambu_mcp import profiles

    machine = "Bambu Lab X2D 0.4 nozzle"
    name = "PLA @BBL P1S 0.4 nozzle"
    presets = tmp_path / "system"
    (presets / "filament").mkdir(parents=True)
    (presets / "filament" / "p1.json").write_text(json.dumps({
        "name": name, "instantiation": "true", "compatible_printers": ["Bambu Lab P1S 0.4 nozzle"],
    }))
    monkeypatch.setattr(profiles, "SYSTEM_DIR", presets)
    monkeypatch.setattr(profiles, "USER_DIR", tmp_path / "empty")
    library = profiles.PresetLibrary(tmp_path / "cache")
    assert not library.fits_printer("filament", name, machine)
    with pytest.raises((KeyError, ValueError, profiles.PresetError)):
        library.find("filament", name, machine)


def test_x2d_label_with_wrong_machine_template_is_rejected(api, tmp_path, monkeypatch):
    from bambu_mcp import profiles

    presets = tmp_path / "system"
    (presets / "machine").mkdir(parents=True)
    for label, marker in [(api.PRINTER, "X2D"), ("Bambu Lab P1S 0.4 nozzle", "P1S")]:
        (presets / "machine" / f"{marker}.json").write_text(json.dumps({
            "name": label, "instantiation": "true", "machine_start_gcode": f"; {marker} template",
        }))
    monkeypatch.setattr(profiles, "SYSTEM_DIR", presets)
    monkeypatch.setattr(profiles, "USER_DIR", tmp_path / "empty")
    library = profiles.PresetLibrary(tmp_path / "cache")
    monkeypatch.setattr(api, "lib", lambda: library)
    project = make_project(api)
    project.settings["machine_start_gcode"] = "; P1S template"
    project.save()
    seen = []
    monkeypatch.setattr(api.slicer, "slice_project", lambda *_: seen.append("called") or {})
    try:
        api.slice("Sample")
    except (api.ToolError, profiles.PresetError, ValueError):
        pass
    assert not seen, "The unverified template reached the slicer"


@pytest.mark.parametrize("known", [["01P-dummy"], ["20P-first", "20P-second"]])
def test_implicit_selection_requires_one_matching_x2d(api, monkeypatch, known):
    api.CONFIG.write_text(json.dumps({"printer": {"ip": "192.168.1.99", "access_code": "dummy"}}))
    monkeypatch.setattr(api.prn, "known_printers_from_studio", lambda: known)
    monkeypatch.setattr(api.prn, "discover", lambda *_: [])
    with pytest.raises((RuntimeError, ValueError, api.ToolError)):
        api._printer_conn()


def test_ambiguous_external_spool_cannot_select_wrong_material(api, monkeypatch):
    status = idle_status()
    status["external_spools"] = {
        "main": {"type": "PLA", "name": "PLA", "color": "#FFFFFF"},
        "auxiliary": {"type": "TPU", "name": "TPU", "color": "#000000"},
    }
    monkeypatch.setattr(api, "_status", lambda: status)
    monkeypatch.setattr(api, "_spool_preset", lambda spool, _: (spool["type"], None))
    try:
        names, _, _, _ = api._pick_filaments(["external"], None, ["auxiliary"], api.PRINTER)
    except (ValueError, KeyError, api.ToolError):
        return
    assert names == ["TPU"]
