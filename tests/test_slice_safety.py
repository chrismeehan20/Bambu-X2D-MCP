"""Regression tests for slice provenance, toolpath validation and bounded previews."""
import io
import json
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

import pytest

from bambu_mcp import slicer, threemf as mf, toolpath, workspace as ws
from test_everyday_projects import CUSTOM, PAUSE, add, events
from test_x2d_studio_regressions import create, studio


PLATE = '<plate><metadata key="index" value="1"/><filament id="1" used_m="0.001"/></plate>'
GCODE = b"""; total layer number: 1
; CHANGE_LAYER
; Z_HEIGHT: 0.2
G1 X10 Y10
G1 X20 Y20 E1
; EXECUTABLE_BLOCK_END
"""


def sliced(tmp_path, body=GCODE, metadata=PLATE, **extra):
    out = tmp_path / "test.gcode.3mf"
    with ZipFile(out, "w", ZIP_DEFLATED) as archive:
        archive.writestr("Metadata/plate_1.gcode", body)
        archive.writestr("Metadata/slice_info.config", f"<config>{metadata}</config>")
        for name, data in extra.items():
            archive.writestr(name, data)
    return out


@pytest.mark.parametrize("body", [
    b"; total layer number: 0\nG1 X10 E2\n; EXECUTABLE_BLOCK_END\n",
    b"G1 X0 E10\n" + GCODE.replace(b"X20 Y20 E1", b"X20 Y20"),
    GCODE + b"M104 S200\n",
    GCODE.replace(b"BLOCK_END", b"BLOCK_ENDLESS"),
    GCODE.replace(b"1\n; CHANGE", b"2\n; CHANGE").replace(b"; EXECUTABLE", b"; Z_HEIGHT: 0.4\n; EXECUTABLE"),
    GCODE.replace(b"G1 X10 Y10", b"M82\nG92 E2\nG1 X10 Y10"),
])
def test_incomplete_paths_are_not_whole_prints(tmp_path, body):
    row, = slicer.summarize_sliced(sliced(tmp_path, body))["plates"]
    assert row["toolpath_problems"] and not row["toolpath"]["complete"]


def test_toolpath_detects_compact_commands_without_reading_comments(tmp_path):
    raw = GCODE.replace(b"G1 X10", b" M104S247; S300\nm190 r75\nM141 S45\nM400\tU1;resume\nM400 U10\nG1 X10")
    read = toolpath.scan(sliced(tmp_path, raw), 1)
    assert read.max_temp == {"nozzle": 247, "bed": 75, "chamber": 45}
    assert read.pauses == [0.2]


def test_support_layers_require_actual_support_extrusion(tmp_path):
    raw = GCODE.replace(b"G1 X10", b"; FEATURE: Support\n; FEATURE: Inner wall\nG1 X10")
    assert not toolpath.scan(sliced(tmp_path, raw), 1).support_layers
    raw = GCODE.replace(b"G1 X10", b"; FEATURE: Support\nG1 X10 E1\n; FEATURE: Support interface\nG1 X10")
    assert toolpath.scan(sliced(tmp_path, raw), 1).support_layers == 1


def test_event_matches_are_one_to_one_and_cover_filament_changes():
    custom = {"event": "custom G-code", "height_mm": 0.2, "commands": [{"command": "M106 S100"}]}
    pause = {"event": "pause", "height_mm": 0.2}
    change = {"event": "filament change", "height_mm": 0.4, "to_filament": 2}
    template = {"event": "printer template", "height_mm": 0.2}
    path = toolpath.Toolpath(layers=[0.2, 0.4], pauses=[0.2, 0.2], tool_changes=[(0.4, 1)],
                             custom=[(0.2, ["M106 S100"]), (0.4, ["M106 S200"])])
    report = toolpath.compare_events([custom, custom, pause, change, template], path)
    assert report["missing"] == ["custom G-code at 0.2 mm", "filament change at 0.4 mm"]
    assert report["unexpected"] == ["pause at 0.2 mm", "custom G-code at 0.4 mm"]


def test_duplicate_plate_and_duplicate_approvals_are_ambiguous():
    pl = events(PAUSE)
    with pytest.raises(ValueError, match="plate"):
        mf._clean_events(pl.replace(b"</plate>", b"</plate><plate><plate_info id='01'/></plate>"), False)
    with pytest.raises(ValueError, match="duplicate custom"):
        mf._clean_events(events(CUSTOM, CUSTOM), False)


@pytest.mark.parametrize("bad", [b"nan", b"inf", b"-1"])
def test_invalid_layer_heights_are_refused(tmp_path, bad):
    with pytest.raises(toolpath.ToolpathError, match="height"):
        toolpath.scan(sliced(tmp_path, GCODE.replace(b"0.2", bad)), 1)


def test_large_custom_sections_are_bounded(tmp_path, monkeypatch):
    monkeypatch.setattr(toolpath, "MAX_CUSTOM_BYTES", 10)
    raw = GCODE.replace(b"G1 X10", b"; CUSTOM_GCODE\nM117 hello world\n; FEATURE: Inner wall\nG1 X10")
    with pytest.raises(toolpath.ToolpathError, match="custom G-code"):
        toolpath.scan(sliced(tmp_path, raw), 1)


def test_each_toolpath_needs_exactly_one_metadata_plate(tmp_path):
    with pytest.raises(slicer.SlicerError, match="duplicate plate"):
        slicer.summarize_sliced(sliced(tmp_path, metadata=PLATE * 2))
    with pytest.raises(slicer.SlicerError, match="matching plate"):
        slicer.summarize_sliced(sliced(tmp_path, **{"Metadata/plate_2.gcode": GCODE}))
    with pytest.raises(slicer.SlicerError, match="duplicate filament"):
        slicer.summarize_sliced(sliced(tmp_path, metadata=PLATE.replace("</plate>", '<filament id="1"/></plate>')))
    with pytest.raises(slicer.SlicerError, match="checksum"):
        slicer.summarize_sliced(sliced(tmp_path, **{"Metadata/plate_1.gcode.md5": b"x" * 2048}))


def test_malformed_filament_quantities_are_not_preflighted(tmp_path):
    with pytest.raises(slicer.SlicerError, match="non-finite"):
        slicer.summarize_sliced(sliced(tmp_path, metadata=PLATE.replace("0.001", "nan")))


def test_one_archive_read_for_all_plates(tmp_path, monkeypatch):
    second = PLATE.replace('value="1"', 'value="2"')
    path = sliced(tmp_path, metadata=PLATE + second, **{"Metadata/plate_2.gcode": GCODE})
    calls = []
    digest = toolpath.hashlib.file_digest
    monkeypatch.setattr(toolpath.hashlib, "file_digest", lambda stream, algo: calls.append(algo) or digest(stream, algo))
    assert len(slicer.summarize_sliced(path)["plates"]) == 2
    assert calls == ["sha256"]


def test_in_place_change_cannot_poison_cached_scan(tmp_path, monkeypatch):
    path = sliced(tmp_path, GCODE + b"; cache test\n")
    original = path.read_bytes()
    digest = toolpath.hashlib.file_digest

    def change_after_hash(stream, algo):
        result = digest(stream, algo)
        sliced(tmp_path, GCODE + b"M104 S300\n; a longer file\n")
        return result

    with monkeypatch.context() as patch:
        patch.setattr(toolpath.hashlib, "file_digest", change_after_hash)
        with pytest.raises(toolpath.ToolpathError, match="changed"):
            toolpath.scan(path, 1)
    path.write_bytes(original)
    assert not toolpath.scan(path, 1).problems()


def test_pause_inside_an_approved_custom_block_is_counted_once(tmp_path):
    raw = GCODE.replace(b"G1 X10", b"; CUSTOM_GCODE\nM106 S50\nM400 U1\n; FEATURE: Wall\nG1 X10")
    commands = [{"command": "M106 S50"}, {"command": "M400 U1"}]
    expected = [{"event": "custom G-code", "height_mm": 0.2, "commands": commands}]
    report = toolpath.compare_events(expected, toolpath.scan(sliced(tmp_path, raw), 1))
    assert not report["unexpected"] and report["pauses_when_tall"] == ["0"]


def test_slice_limits_before_hash_and_no_heavy_mesh_load(tmp_path, monkeypatch):
    path = sliced(tmp_path, **{"3D/Objects/object_1.model": b"x" * 5000, "Metadata/plate_1.png": b"x" * 5000})
    monkeypatch.setattr(mf, "_MAX_PROJECT", 1024)
    p = mf.Project(path, slice_only=True, metadata_only=True)
    assert all(len(data) < 1024 for data in p.files.values())
    with pytest.raises(ValueError, match="cannot be saved"):
        p.save()
    monkeypatch.setattr(toolpath, "MAX_ARCHIVE", 64)
    monkeypatch.setattr(ws, "digest", lambda *_: pytest.fail("oversize file was hashed"))
    with pytest.raises(ValueError, match="at most"):
        ws.slice_digest(path)


def test_failed_publication_cannot_replace_the_current_slice(tmp_path, monkeypatch):
    folder = tmp_path / "Test"
    folder.mkdir()
    project = folder / "project.3mf"
    project.write_bytes(b"settings")
    old = ws.publish_slice(folder, ws.digest(project), sliced(tmp_path), [1])
    another = sliced(tmp_path, GCODE + b"\n")
    real_replace = Path.replace

    def replace(path, target):
        if target.parent.name == ws.LEDGER:
            raise OSError("ledger unavailable")
        return real_replace(path, target)

    monkeypatch.setattr(Path, "replace", replace)
    with pytest.raises(OSError, match="ledger"):
        ws.publish_slice(folder, ws.digest(project), another, [1])
    assert ws.current_slice(folder) == old
    assert ws.made_here(tmp_path, old, ws.digest(old)) == folder.name


def test_manifest_plates_must_be_unique_positive_integers(tmp_path):
    folder = tmp_path / "Test"
    folder.mkdir()
    project = folder / "project.3mf"
    project.write_bytes(b"settings")
    ws.publish_slice(folder, ws.digest(project), sliced(tmp_path), [1])
    manifest = folder / "current-slice.json"
    record = json.loads(manifest.read_text())
    for bad in ([1, 1], [True], [0], "1"):
        manifest.write_text(json.dumps({**record, "plates": bad}))
        with pytest.raises(ValueError, match="stale"):
            ws.current_slice(folder, 1)


def test_preview_streams_even_a_dense_single_layer(tmp_path, monkeypatch):
    from bambu_mcp import render

    body = GCODE.replace(b"G1 X20 Y20 E1", b"G1 X20 Y20 E1\nG1 X40 Y20 E2\n" * 100)
    path = sliced(tmp_path, body)
    read = toolpath.scan(path, 1)
    monkeypatch.setattr(render, "_SEGMENTS", 32)
    paths, = render._sample_layers(io.BytesIO(body), read)
    assert 0 < sum(len(points) for _, points in paths[0]) <= 32
    read_member = ZipFile.read

    def bounded_read(archive, name, *args):
        assert not str(getattr(name, "filename", name)).endswith(".gcode")
        return read_member(archive, name, *args)

    monkeypatch.setattr(ZipFile, "read", bounded_read)
    assert render.render_toolpath(path, 1).startswith(b"\x89PNG")


def test_studio_filament_change(studio, models):
    """Real CLI with generated disposable geometry. No printer or Studio window."""
    create(studio, models)
    source = studio._load("Check").path
    add(source, **{mf.LAYER_EVENTS: events({"top_z": "5", "type": "2", "extruder": "2"},
                                          {"top_z": "7", "type": "4", "extra": "M106 S50"})})
    result = studio.slice("Check")
    path = toolpath.scan(Path(result["file"]), 1)
    report = toolpath.compare_events(studio._load("Check").layer_events(1), path)
    assert not report["missing"] and not report["unexpected"]
    assert len(report["found"]) == 2
