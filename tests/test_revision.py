"""Guard the handoff between the project, the slice and the user."""
import json
import os
import zipfile
from pathlib import Path

import pytest

from bambu_mcp import workspace, preflight
from test_x2d_regressions import api, checked, make_project, record_slice


@pytest.mark.parametrize("replace", ["project", "toolpath"])
def test_every_consumer_rechecks_content_even_with_old_timestamp(api, checked, replace, tmp_path):
    path = checked[0] if replace == "toolpath" else api._load("Sample").path
    before = path.stat()
    data = bytearray(path.read_bytes())
    data[25] ^= 1
    path.write_bytes(data)
    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
    for call in (api.check_print, api.sliced_thumbnail, api.open_in_bambu_studio,
                 lambda name: api.export_project(name, "copy.gcode.3mf", sliced=True)):
        with pytest.raises(api.ToolError, match="stale"):
            call("Sample")
    assert api.list_projects()[0]["last_sliced"] is None
    assert not (tmp_path / "copy.gcode.3mf").exists()


def test_gui_rechecks_each_revision_and_never_advises_printing(api, checked, monkeypatch):
    artifact, _ = checked
    api.CONFIG.write_text(json.dumps({"allow_gui": False}))
    assert api.open_in_bambu_studio("Sample")["status"] == "blocked"
    api.CONFIG.write_text("{}")
    opened = []

    def handoff(path):
        opened.append(path)
        return "loaded", path.stem

    monkeypatch.setattr(api.slicer, "open_in_studio", handoff)
    for _ in range(2):
        result = api.open_in_bambu_studio("Sample")
        assert "print" not in result["message"].lower()
        assert result["revision"] == artifact.name[:16]
        assert Path(result["file"]).read_bytes() == artifact.read_bytes()
    assert len(opened) == 2 and opened[0].name[:28] != opened[1].name[:28]
    assert api.slicer._expected_title(opened[0]) != api.slicer._expected_title(opened[1])
    with pytest.raises(api.ToolError, match="Plate 2"):
        api.sliced_thumbnail("Sample", 2)


def test_export_policy_and_legacy_jobs(api, tmp_path):
    proj = make_project(api)
    exports = tmp_path / "exports"
    api.CONFIG.write_text(json.dumps({"export_dir": str(exports)}))
    for name in ("../somewhere.3mf", "notes.txt", "editable.gcode.3mf"):
        with pytest.raises(api.ToolError):
            api.export_project("Sample", name, overwrite=True)
    out = exports / "valid.3mf"
    api.export_project("Sample", out.name)
    out.write_text("keep me")
    with pytest.raises(api.ToolError, match="already exists"):
        api.export_project("Sample", out.name)
    assert out.read_text() == "keep me"
    api.export_project("Sample", out.name, overwrite=True)
    assert out.read_bytes() == proj.path.read_bytes()
    with zipfile.ZipFile(proj.path, "a") as archive:
        archive.writestr("Metadata/plate_1.gcode", "; old")
    with pytest.raises(api.ToolError, match="old slice"):
        api.export_project("Sample", "legacy.3mf")


def test_edit_failures_preserve_history_and_personal_files(api):
    proj = make_project(api)
    history = proj.path.parent / "history"
    history.mkdir()
    other = history / "123-personal.3mf"
    other.write_bytes(b"keep")
    api.CONFIG.write_text(json.dumps({"undo_history_depth": 1}))
    api.set_settings("Sample", {"wall_loops": 4})
    before = proj.path.read_bytes()
    with pytest.raises(api.ToolError, match="XML"):
        api.rename_object("Sample", "1", "bad\x01name")
    for args in ({"filament": 1}, {"nozzle": "main"}):
        with pytest.raises(api.ToolError, match="shared"):
            api.set_settings("Sample", {"curr_bed_type": "Textured PEI Plate"}, **args)
    assert proj.path.read_bytes() == before
    api.undo("Sample")
    assert api._load("Sample").settings["wall_loops"] == "2" and other.read_bytes() == b"keep"


def test_detect_external_change_during_an_edit(api, monkeypatch):
    project = make_project(api)
    original = api._save

    def conflicting_edit(name, changed):
        project.settings["wall_loops"] = "5"
        project.save()
        original(name, changed)

    monkeypatch.setattr(api, "_save", conflicting_edit)
    with pytest.raises(api.ToolError, match="changed outside"):
        api.set_settings("Sample", {"wall_loops": 4})
    assert api._load("Sample").settings["wall_loops"] == "5"
    assert not api._history(project.path.parent)


def test_external_edit_during_status_check_cannot_be_ready(api, checked, monkeypatch):
    project = api._load("Sample")

    def status():
        project.settings["wall_loops"] = "6"
        project.save()
        return checked[1]

    monkeypatch.setattr(api, "_status", status)
    with pytest.raises(api.ToolError, match="stale"):
        api.check_print("Sample")


def test_slice_metadata_must_match_the_instance_and_machine(api):
    project = make_project(api)
    result = api.slicer.summarize_sliced(record_slice(project))
    row = result["plates"][0]
    row["object_ids"] = ["1"]
    assert workspace.validate_plates(project, result, 1) == [1]
    row["object_ids"] = ["2"]
    with pytest.raises(ValueError, match="instance"):
        workspace.validate_plates(project, result, 1)
    row["object_ids"] = ["1"]
    row["filaments"][0]["nozzle_mm"] = "0.6"
    with pytest.raises(ValueError, match="diameter"):
        workspace.validate_plates(project, result, 1)


def test_preflight_distinguishes_unknown_from_blocked(api, checked):
    _, state = checked
    state["identity_verified"] = False
    assert api.check_print("Sample")["status"] == "unknown"
    state["identity_verified"] = True
    state["errors"]["print_error"] = {"code": "0001"}
    assert api.check_print("Sample")["status"] == "blocked"


def test_same_spool_is_accounted_for_in_total_and_colour_is_preserved():
    need = {"type": "PLA", "nozzle": "main", "color": "#FFFFFF", "grams": 30, "slot": 1}
    supply = {"type": "PLA", "feeds": "main", "color": "#FFFFFF", "remaining_grams": 50, "slot": "A1"}
    second = {**need, "slot": 2}
    _, problems, _ = preflight.match_spools([need, second], [supply])
    assert any("60.0 g" in s for s in problems)
    rows, problems, unknown = preflight.match_spools(
        [need, {**second, "color": "#000000"}], [supply, {**supply, "color": "#000000", "slot": "A2"}])
    assert not problems and not unknown
    assert [r["loaded_in"][:2] for r in rows] == ["A1", "A2"]
