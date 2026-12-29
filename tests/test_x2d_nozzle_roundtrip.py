"""Check nozzle assignments across a real local Studio CLI slice, export and reinspection."""

import json
from pathlib import Path
import xml.etree.ElementTree as ET
from zipfile import ZipFile

import pytest

from test_x2d_regressions import idle_status
from test_x2d_studio_regressions import studio  # noqa: F401  (isolated pytest fixture)


def _plate_nozzles(path):
    """Use Studio's per-plate records. Auto mode can leave the global map stale."""
    with ZipFile(path) as archive:
        plate, = ET.fromstring(archive.read("Metadata/slice_info.config")).findall("plate")
        model, = ET.fromstring(archive.read("Metadata/model_settings.config")).findall("plate")
    side = {"1": "main", "2": "auxiliary"}
    groups = {n.attrib["id"]: side[n.attrib["extruder_id"]] for n in plate.findall("nozzle")}
    actual = {int(f.attrib["id"]): groups[f.attrib["group_id"]] for f in plate.findall("filament")}
    assert set(actual) == {1, 2}
    for row in (plate, model):
        ids = row.find("metadata[@key='filament_maps']").attrib["value"].split()
        assert actual == {slot: side[n] for slot, n in enumerate(ids, 1)}
    return actual


@pytest.mark.parametrize("assignment", [["main", "auxiliary"], ["auto"]], ids=["manual", "auto"])
def test_nozzles_survive_slice_preflight_and_export(studio, models, tmp_path, monkeypatch, assignment):
    studio.CONFIG.write_text(json.dumps({"export_dir": str(tmp_path / "exports")}))
    studio.new_project(
        "TwoMaterials", [str(models / "base.stl"), str(models / "knob.stl")],
        printer=studio.PRINTER, process="0.20mm Standard @BBL X2D",
        filaments=["Bambu PLA Basic", "Bambu PETG HF"], colors=["#000000", "#FFCC00"],
        nozzles=assignment, plate_type="Textured PEI Plate",
    )
    studio.set_object_settings("TwoMaterials", "knob", {"extruder": 2})
    sliced = studio.slice("TwoMaterials", plate=1)["plates"][0]
    original = studio.ws.current_slice(studio._pdir("TwoMaterials"), 1)
    expected = _plate_nozzles(original)
    if assignment != ["auto"]:
        assert expected == {1: "main", 2: "auxiliary"}
    assert {f["slot"]: f["nozzle"] for f in sliced["filaments"]} == expected

    # This mock has incomplete spool coverage. Check mapping, not print readiness.
    monkeypatch.setattr(studio, "_status", idle_status)
    preflight = studio.check_print("TwoMaterials")
    assert {f["filament"]: f["nozzle"] for f in preflight["filaments"]} == expected
    exported = Path(studio.export_project("TwoMaterials", "plate.gcode.3mf", sliced=True)["exported"])
    assert exported.read_bytes() == original.read_bytes()
    reopened = studio.inspect_sliced_file(str(exported), plate=1)["slice"]
    assert {f["slot"]: f["nozzle"] for f in reopened["filaments"]} == expected
