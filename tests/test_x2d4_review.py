"""x2d.4 review tests. Place alongside test_workflow.py in tests/.

These encode proposed behavior. The CLI tests use generated models and this
repository's isolated Studio fixtures. No live device, UI or client registration.
"""
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
import zipfile

import pytest

from bambu_mcp import connection, preflight, printer, setup_cli, slicer, threemf as mf
from test_connection import config, modify, PIN
from test_everyday_projects import PAUSE, add, events
from test_x2d_regressions import api, checked, idle_status
from test_x2d_studio_regressions import studio, PLA, PETG


def new_example(studio, models, *, two=False):
    studio.new_project("Example", [str(models / "base.stl")], printer=studio.PRINTER,
                       filaments=[PLA, PETG] if two else [PLA],
                       nozzles=["main", "auxiliary"] if two else ["main"],
                       colors=["#FFFFFF", "#888888"] if two else ["#FFFFFF"], plate_type="High Temp Plate")
    return studio._load("Example").path


def test_old_workspace_file_is_not_ready_by_path(studio, models, monkeypatch):
    new_example(studio, models)
    monkeypatch.setattr(studio, "_status", idle_status)
    old = studio.slice("Example")["file"]
    assert studio.check_print("Example")["ready"]
    studio.set_settings("Example", {"wall_loops": 5})
    with pytest.raises(studio.ToolError, match="stale"):
        studio.check_print("Example")
    try:
        result = studio.inspect_sliced_file(old)
    except studio.ToolError as exc:
        assert "stale" in str(exc).lower() or "workspace" in str(exc).lower()
    else:
        assert not result["check"]["ready"]


def test_old_workspace_file_is_not_handed_off_by_path(studio, models, monkeypatch):
    new_example(studio, models)
    old = studio.slice("Example")["file"]
    studio.set_settings("Example", {"wall_loops": 5})
    calls = []
    monkeypatch.setattr(studio.slicer, "open_in_studio", lambda path: calls.append(path) or ("opened", ""))
    studio.CONFIG.write_text(json.dumps({"allow_gui": True}))
    try:
        studio.open_sliced_file(old)
    except studio.ToolError as exc:
        assert "stale" in str(exc).lower() or "workspace" in str(exc).lower()
    assert not calls


def test_pause_missing_from_toolpath_survives_into_preflight(studio, models, monkeypatch, tmp_path):
    path = tmp_path / "insert.3mf"
    path.write_bytes(new_example(studio, models).read_bytes())
    add(path, **{mf.LAYER_EVENTS: events({**PAUSE, "top_z": "15"})})  # height of part is 10 mm
    studio.import_project(str(path), "Insert")
    monkeypatch.setattr(studio, "_status", idle_status)
    try:
        result = studio.slice("Insert")
    except studio.ToolError as exc:
        assert "pause" in str(exc).lower()
        return
    assert slicer.toolpath_facts(Path(result["file"]), 1)["pauses"] == 0
    check = studio.check_print("Insert")
    assert not check["ready"] and "pause" in json.dumps(check).lower()


def test_preflight_does_not_claim_a_missing_message_will_run(studio, models, monkeypatch, tmp_path):
    path = tmp_path / "message.3mf"
    path.write_bytes(new_example(studio, models).read_bytes())
    event = {"top_z": "15", "type": "4", "extra": "M117 REVIEW"}
    add(path, **{mf.LAYER_EVENTS: events(event)})
    studio.import_project(str(path), "Message")
    monkeypatch.setattr(studio, "_status", idle_status)
    try:
        result = studio.slice("Message")
    except studio.ToolError as exc:
        assert "event" in str(exc).lower() or "custom" in str(exc).lower()
        return
    with zipfile.ZipFile(result["file"]) as z:
        assert b"M117 REVIEW" not in z.read("Metadata/plate_1.gcode")
    check = studio.check_print("Message")
    assert "runs custom G-code at 15 mm" not in json.dumps(check)


@pytest.mark.parametrize("mode", ["explicit-same-printer", "automatic", "explicit-same-filaments"])
def test_settings_from_preserves_unchanged_properties(studio, models, mode):
    source = new_example(studio, models, two=True)
    options = {}
    if mode == "automatic":
        studio.set_filament_nozzles("Example", ["auto"])
    elif mode == "explicit-same-printer":
        options["printer"] = studio.PRINTER
    else:
        options["filaments"] = [PLA, PETG]
    studio.new_project("Reuse", [str(models / "base.stl")], settings_from=str(source), **options)

    def properties(name):
        p = studio._load(name)
        return (p.settings["curr_bed_type"], p.settings["filament_colour"],
                p.filament_map_mode(1), p.filament_nozzles(1))
    assert properties("Reuse") == properties("Example")


def test_add_models_cannot_commit_a_missing_material(studio, models):
    studio.new_project("Parts", [str(models / "base.stl"), str(models / "knob.stl")],
                       filaments=[PLA, PETG], nozzles=["main", "auxiliary"])
    studio.set_object_settings("Parts", "knob", {"extruder": 2})
    source = str(studio._load("Parts").path)
    path = new_example(studio, models)
    original = path.read_bytes()
    try:
        studio.add_models("Example", [source], auto_arrange=False)
    except studio.ToolError:
        assert path.read_bytes() == original
    else:
        p = studio._load("Example")
        assert max(p.filaments_used()) <= p.filament_count()


def test_zero_extrusion_is_not_a_printable_toolpath(api, checked, tmp_path):
    artifact, _ = checked
    path = tmp_path / "unfinished.gcode.3mf"
    raw = b"G1 E0\n"
    with zipfile.ZipFile(artifact) as src, zipfile.ZipFile(path, "w") as z:
        z.writestr("Metadata/slice_info.config", src.read("Metadata/slice_info.config"))
        z.writestr("Metadata/plate_1.gcode", raw)
        z.writestr("Metadata/plate_1.gcode.md5", hashlib.md5(raw, usedforsecurity=False).hexdigest())
        z.writestr(mf.PROJECT_SETTINGS, json.dumps({"printer_settings_id": api.PRINTER}))
    assert not slicer.summarize_sliced(path)["plates"][0]["has_toolpath"]


def test_adding_a_short_spool_cannot_invalidate_a_working_allocation():
    material = dict(slot=1, type="PLA", grams=30, nozzle="main", color="#FFFFFF", filament_id="GFA00")
    spool = dict(slot="A1", type="PLA", color="#FFFFFF", feeds="main", remaining_grams=80, filament_id="GFA00")
    requirements = [material, {**material, "slot": 2}]
    for inventory in ([spool], [spool, {**spool, "slot": "A2", "remaining_grams": 5}]):
        rows, blocked, unknown = preflight.match_spools(requirements, inventory)
        assert not blocked and not unknown and all(row["loaded_in"].startswith("A1:") for row in rows)


def test_newline_between_layer_attributes_is_valid():
    raw = events(PAUSE).replace(b' extra=', b'\n  extra=')
    data, _ = mf._clean_events(raw, False)
    assert data and b"Drop in magnets" in data


def test_distinct_camera_pin_is_not_saved_when_camera_check_fails(config, monkeypatch, report):
    modify(config, allow_camera=True, printer={"paired_serial": "", "mqtt_sha256": "", "camera_sha256": ""})
    monkeypatch.setattr(connection, "at_terminal", lambda: True)
    monkeypatch.setattr(printer, "certificate_fingerprint", lambda ip, port, **kw: PIN if port == 8883 else "c"*64)
    monkeypatch.setattr(printer, "fetch_report", lambda *a, **kw: report())
    answers = iter(["y", "n"])
    monkeypatch.setattr("builtins.input", lambda prompt: next(answers, "n"))

    def fail_camera(*args, **kwargs):
        raise printer.AuthenticationError("simulated camera failure")

    monkeypatch.setattr(printer, "camera_snapshot", fail_camera)
    connection.pair(config)
    assert not json.loads(config.read_text())["printer"].get("camera_sha256")


def test_failed_client_update_keeps_old_registration_and_reports_failure(config, monkeypatch):
    registered = True

    def command(args, **kwargs):
        nonlocal registered
        if args[2] == "remove":
            registered = False
        refused = args[2] == "add" or args[2] == "get" and args[3].endswith("-new")
        return SimpleNamespace(returncode=int(refused), stdout="", stderr="simulated refusal")

    monkeypatch.setattr(connection, "at_terminal", lambda: True)
    monkeypatch.setattr(setup_cli, "add_to_claude_app", lambda *args: None)
    monkeypatch.setattr(setup_cli, "_cli_entry", lambda tool, name: {"command": "old"} if name == setup_cli.NAME else None)
    monkeypatch.setattr(setup_cli.shutil, "which", lambda name: "mock-codex" if name == "codex" else None)
    monkeypatch.setattr(setup_cli.subprocess, "run", command)
    monkeypatch.setattr("builtins.input", lambda *_: "y")
    rc = setup_cli.run(config, lambda camera: {"checks": [], "overall": "ok"})
    assert (registered, rc == 0) == (True, False)


def test_an_unrelated_process_does_not_confirm_studio_opened_my_file(tmp_path, monkeypatch):
    monkeypatch.setattr(slicer.subprocess, "run", lambda *a, **kw: SimpleNamespace(returncode=0))
    monkeypatch.setattr(slicer.time, "sleep", lambda *_: None)
    monkeypatch.setattr(slicer, "studio_gui_instances", lambda: [(101, None), (102, "unrelated.3mf")])
    assert not slicer._own_window(tmp_path / "requested.3mf", {101})


def test_petg_undo_cannot_be_marked_ready_through_external_inspection(studio, models, monkeypatch):
    """Same two-material scenario as the previous review, through the new path-based tool."""
    studio.new_project("Pair", [str(models / "base.stl"), str(models / "knob.stl")],
                       printer=studio.PRINTER, filaments=[PLA, PETG], colors=["#FFFFFF", "#FFCC00"],
                       nozzles=["main", "main"])
    studio.set_object_settings("Pair", "knob", {"extruder": 2})
    studio.set_filament_nozzles("Pair", ["main", "auxiliary"])
    report = idle_status()
    report["ams"].append({"feeds_nozzle": "auxiliary", "trays": [
        {"slot": "B1", "type": "PETG", "name": "PETG HF", "color": "#FFCC00",
         "filament_id": "GFG02", "remaining_grams": 600}]})
    monkeypatch.setattr(studio, "_status", lambda: report)
    old = studio.slice("Pair")
    assert studio.check_print("Pair")["ready"]
    studio.undo("Pair")
    assert studio.project_summary("Pair")["filaments"][1]["nozzle"] == "main"
    with pytest.raises(studio.ToolError, match="stale"):
        studio.check_print("Pair")
    try:
        by_path = studio.inspect_sliced_file(old["file"])
    except studio.ToolError as exc:
        assert "stale" in str(exc).lower() or "workspace" in str(exc).lower()
    else:
        assert not by_path["check"]["ready"], by_path["check"]
