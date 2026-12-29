"""No printer or desktop automation. The last tests use the installed Studio CLI with temporary projects."""
import json
from pathlib import Path

import numpy as np
import pytest

from bambu_mcp import planning, printability, threemf
from test_x2d_regressions import api, make_project
from test_x2d_studio_regressions import studio


def test_plate_geometry_nozzle_reach_and_no_edits(api):
    source = make_project(api)
    initial = source.path.read_bytes()
    p1 = api.analyze_printability("Sample")["objects"][0]
    assert p1["name"] == "Part1" and p1["nozzle"] == "main"
    assert p1["size_xyz_mm"] == [10, 10, 10] and p1["contact_mm2"] == 100
    assert p1["overhang_mm2"] == p1["boundary_edges"] == p1["thin_samples"] == 0
    assert p1["wall_samples"] > 0
    p2 = api.analyze_printability("Sample", plate=2)["objects"][0]
    assert p2["nozzle"] == "auxiliary" and p2["reachable_by"] == ["main"]
    assert not p2["within_reach"]
    assert source.path.read_bytes() == initial
    with pytest.raises(api.ToolError, match="existing plate"):
        api.analyze_printability("Sample", plate=0)


def test_mirrored_thin_wall_and_bad_topology():
    mesh = threemf.box_mesh((20, 0.5, 10))
    matrix = threemf.translate(dz=5) @ np.diag([-1, 1, 1, 1])
    counts, thin, _ = printability._measure(mesh, matrix, 0.4)
    assert counts["thin_samples"] and min(thin) == pytest.approx(0.5)
    assert counts["contact_mm2"] == 10 and counts["overhang_mm2"] == 0
    mesh.triangles = mesh.triangles[:-1]
    counts, thin, _ = printability._measure(mesh, matrix, 0.4)
    assert counts["boundary_edges"] == 3 and counts["unprobed_parts"] == 1 and not thin


def test_trapped_support_clearance():
    # Two closed meshes in one positive part separated by a 4 mm gap.
    block = threemf.box_mesh((10, 10, 2))
    combined = threemf.Mesh(
        np.vstack([block.vertices, block.vertices + [0., 0., 6.]]),
        np.vstack([block.triangles, block.triangles + len(block.vertices)]),
    )
    counts, _, gaps = printability._measure(combined, threemf.translate(dz=1), 0.4)
    assert counts["overhang_mm2"] == 100
    assert counts["tight_clearances"] and min(gaps) == pytest.approx(4)


def _create(studio, models):
    studio.new_project("Compare", [str(models / "base.stl")], printer=studio.PRINTER,
                       process="0.20mm Standard @BBL X2D", filaments=["Bambu PLA Basic"],
                       colors=["#000000"], plate_type="Textured PEI Plate")


def _files(project):
    return {p.relative_to(project): p.read_bytes() for p in project.rglob("*") if p.is_file()}


def test_real_support_options_leave_slice_and_history_intact(studio, models):
    _create(studio, models)
    studio.set_settings("Compare", {"wall_loops": 3})
    original = studio.slice("Compare", plate=1)
    folder = studio._pdir("Compare")
    before = _files(folder)
    report = studio.compare_slices("Compare", priority="supports")
    assert not report["rejected"], report
    assert {r["name"] for r in report["ranked"]} == {"current", "tree", "normal"}
    assert report["suggested"] in {"current", "normal", "tree"}
    assert all(r["print_time_seconds"] and r["filament_grams"] for r in report["ranked"])
    assert _files(folder) == before
    assert studio.ws.current_slice(folder, 1) == Path(original["file"])
    json.dumps(report, allow_nan=False)


def test_real_orientation_returns_reproducible_edit(studio, models):
    _create(studio, models)
    studio.rotate_object("Compare", "base", axis="x", degrees=90)
    folder = studio._pdir("Compare")
    before = _files(folder)
    report = studio.optimize_orientation("Compare", "base", priority="time")
    assert not report["rejected"], report
    assert len(report["ranked"]) == 6
    assert sorted(set(r["contact_mm2"] for r in report["ranked"])) == [300, 400, 1200]
    assert _files(folder) == before
    target = next(r for r in report["ranked"] if r["contact_mm2"] == 1200)
    edit, = target["edits"]
    studio.rotate_object(**edit["arguments"])
    metrics = studio.analyze_printability("Compare")
    assert metrics["objects"][0]["contact_mm2"] == 1200
    sliced = studio.slice("Compare", plate=1)["plates"][0]
    assert sliced["filament_grams"] == target["filament_grams"]
    assert sliced["print_time_seconds"] == target["print_time_seconds"]


def test_real_variants(studio, models):
    _create(studio, models)
    report = studio.compare_slices("Compare", variants=[{"layer_height": 0.16, "wall_loops": 4,
                                                          "sparse_infill_density": "30%", "supports": "normal"}])
    assert not report["rejected"], report
    by_name = {r["name"]: r for r in report["ranked"]}
    assert by_name["variant_1"]["layers"] > by_name["current"]["layers"]
    assert by_name["variant_1"]["filament_grams"] > by_name["current"]["filament_grams"]
    assert not by_name["current"]["edits"]
    assert by_name["variant_1"]["edits"][0]["arguments"]["settings"]["enable_support"] == 1


def test_real_overhang_and_support_toolpaths(studio, tmp_path):
    import trimesh

    # A T beam with a 16 mm ledge either side of the stem, extruded 12 mm in Y.
    outline = [(-4, 0), (4, 0), (4, 12), (20, 12), (20, 16), (-20, 16), (-20, 12), (-4, 12)]
    front = [(0, 1, 2), (0, 2, 7), (2, 3, 4), (2, 4, 5), (7, 2, 5), (7, 5, 6)]
    faces = front + [(k + 8, j + 8, i + 8) for i, j, k in front]
    for i in range(8):
        j = (i + 1) % 8
        faces.extend([(i, i + 8, j + 8), (i, j + 8, j)])
    beam = trimesh.Trimesh([(x, y, z) for y in (-6, 6) for x, z in outline], faces)
    beam.export(tmp_path / "beam.stl")
    studio.new_project("Bridge", [str(tmp_path / "beam.stl")], printer=studio.PRINTER,
                       process="0.20mm Standard @BBL X2D", filaments=["Bambu PLA Basic"],
                       colors=["#000000"], plate_type="Textured PEI Plate")
    geometry = studio.analyze_printability("Bridge")["objects"][0]
    assert geometry["overhang_mm2"] == 384 and geometry["contact_mm2"] == 96
    report = studio.compare_slices("Bridge", supports=["off", "normal", "tree"], priority="supports")
    assert not report["rejected"], report
    by_name = {r["name"]: r for r in report["ranked"]}
    assert by_name["off"]["review"] and not by_name["off"]["support_extrusion_mm"]
    assert report["suggested"] in ("tree", "normal")
    for name in ("tree", "normal"):
        assert by_name[name]["support_layers"] > 0 and by_name[name]["support_extrusion_mm"] > 0
    assert (by_name[report["suggested"]]["support_extrusion_mm"] ==
            min(by_name[k]["support_extrusion_mm"] for k in ("tree", "normal")))


@pytest.mark.parametrize("options", [
    {"supports": ["off", "off"]}, {"supports": []}, {"supports": ["normal", "bad"]},
    {"supports": ["off", "normal"], "variants": [{"wall_loops": 4}]},
    {"variants": [{"machine_start_gcode": "ignored"}]}, {"variants": [{"post_process": "ignored"}]},
    {"variants": [{"layer_height": float("nan")}]}, {"variants": [{"wall_loops": True}]},
    {"variants": [{"sparse_infill_density": "200%"}]}, {"variants": [{"supports": "current"}]},
    {"variants": [{"wall_loops": 2}] * 6},
])
def test_reject_unbounded_or_unknown_settings(options):
    with pytest.raises(ValueError):
        planning.alternatives(**options)


def test_geometry_limits_count_instances(api, monkeypatch):
    make_project(api)
    monkeypatch.setattr(printability, "MAX_TRIANGLES", 11)
    with pytest.raises(api.ToolError, match="Simplify"):
        api.analyze_printability("Sample")


def test_orientation_requires_correct_plate_or_unique_instance(api):
    project = make_project(api, linked=True)
    with pytest.raises((ValueError, KeyError), match="linked"):
        planning.orientations(project, 1, "Part1", "tree")


def test_untrusted_project_cannot_run_comparison(api):
    # Synthetic project lacks an installed, verified profile and must never reach the CLI.
    project = make_project(api)
    project.settings["machine_start_gcode"] = "Unexpected command"
    project.save()
    with pytest.raises(api.ToolError):
        api.compare_slices("Sample")


def test_failed_trial_cleans_up_and_never_publishes(api, monkeypatch):
    project = make_project(api)
    before = _files(project.path.parent)
    temp_paths = []

    def fail(src, dest, plate, *, timeout):
        assert 0 < timeout <= planning.PER_SLICE_SECONDS
        assert src.parent == dest.parent and src.parent != project.path.parent
        assert src.exists() and plate == 1
        temp_paths.append(src.parent)
        raise api.slicer.SlicerError("trial failed")

    monkeypatch.setattr(api.slicer, "slice_project", fail)
    result = planning.compare("Sample", project, 1, planning.alternatives(), "time", lambda p: None, None)
    assert len(temp_paths) == len(result["rejected"]) == 3
    assert all(not p.exists() for p in temp_paths)
    assert not result["ranked"] and not result["suggested"]
    assert _files(project.path.parent) == before


def test_changed_source_refuses_results(api, monkeypatch):
    project = make_project(api)
    project.settings["curr_bed_type"] = "Textured PEI Plate"
    project.save()
    monkeypatch.setattr(api, "_verify_presets", lambda _: None)
    monkeypatch.setattr(api, "_editable", lambda *args: None)

    def change(*args, **kwargs):
        project.settings["wall_loops"] = "4"
        project.save()
        raise api.slicer.SlicerError("comparison unavailable")

    monkeypatch.setattr(api.slicer, "slice_project", change)
    with pytest.raises(api.ToolError, match="changed during comparison"):
        api.compare_slices("Sample")
