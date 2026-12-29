"""Studio CLI to Preview conversion, with synthetic data only."""
import hashlib
import xml.etree.ElementTree as ET
import zipfile

import pytest

from bambu_mcp import studio_slice as preview, threemf as mf
from test_x2d_regressions import TOOLPATH


def _members():
    def rels(path, kind):
        return (f'<Relationships xmlns="{mf.NS_REL}"><Relationship Id="r1" '
                f'Target="/{path}" Type="{kind}"/></Relationships>').encode()
    return {
        "[Content_Types].xml": b"<Types/>",
        "_rels/.rels": rels(mf.MODEL, preview._MODEL_TYPE),
        mf.MODEL: (f'<model xmlns="{mf.NS_CORE}" xmlns:p="{mf.NS_P}" requiredextensions="p">'
                   '<metadata name="Application">BambuStudio</metadata><resources><object id="4"/>'
                   '</resources><build p:UUID="abc"><item objectid="4"/></build></model>').encode(),
        mf.RELS: rels("3D/Objects/object_1.model", preview._MODEL_TYPE),
        "3D/Objects/object_1.model": b"<model/>",
        mf.PROJECT_SETTINGS: b'{"printer_settings_id": "X2D"}',
        mf.MODEL_SETTINGS: b'<config><object id="4"/><plate><metadata key="plater_id" value="2"/>'
                           b'<metadata key="gcode_file" value="Metadata/plate_2.gcode"/>'
                           b'<metadata key="filament_maps" value="1 1"/><model_instance/>'
                           b'</plate><assemble><assemble_item/></assemble></config>',
        "Metadata/slice_info.config": b'<config><plate><metadata key="index" value="2"/><object name="A"/>'
                                      b'<filament id="1" type="PLA"/></plate></config>',
        "Metadata/_rels/model_settings.config.rels": rels("Metadata/plate_2.gcode", mf.NS_BBS + "/gcode"),
        "Metadata/plate_2.gcode": TOOLPATH.encode(),
        "Metadata/plate_2.gcode.md5": hashlib.md5(TOOLPATH.encode(), usedforsecurity=False).hexdigest().upper().encode(),
        "Metadata/plate_2.png": b"thumbnail",
        "Metadata/plate_2.json": b'{"bed_type":"textured_plate"}',
    }


def _write(tmp_path, members):
    source = tmp_path / "source.gcode.3mf"
    with zipfile.ZipFile(source, "x") as archive:
        for name, content in members.items():
            archive.writestr(name, content)
    return source, tmp_path / "preview.gcode.3mf"


def test_only_geometry_is_removed(tmp_path):
    members = _members()
    source, target = _write(tmp_path, members)
    original = source.read_bytes()
    preview.write_preview(source, target)
    assert original == source.read_bytes() and target.stat().st_mode & 0o777 == 0o600
    with zipfile.ZipFile(target) as archive:
        assert set(archive.namelist()) == members.keys() - {mf.RELS, "3D/Objects/object_1.model"}
        for name in archive.namelist():
            if name not in (mf.MODEL, mf.MODEL_SETTINGS):
                assert archive.read(name) == members[name]
        model = ET.fromstring(archive.read(mf.MODEL))
        assert model.find(mf.C + "metadata").text == "BambuStudio"
        assert model.find(mf.C + "build").get(mf.P + "UUID") == "abc"
        assert not list(model.find(mf.C + "build")) and not list(model.find(mf.C + "resources"))
        plate = ET.fromstring(archive.read(mf.MODEL_SETTINGS))
        assert [n.tag for n in plate] == ["plate"]
        assert [m.get("value") for m in plate[0]] == ["2", "Metadata/plate_2.gcode", "1 1"]
    again = tmp_path / "again.gcode.3mf"
    preview.write_preview(target, again)
    assert again.read_bytes() == target.read_bytes()


@pytest.mark.parametrize("bad", ["missing", "checksum", "duplicate", "unsafe", "other_gcode", "other_model", "repeated_plate",
                                 "other_plate", "xml", "geometry", "relationship", "root_relationship"])
def test_refuses_ambiguous_or_unsafe_slice(tmp_path, bad):
    members = _members()
    if bad == "missing":
        del members[mf.MODEL]
    elif bad == "checksum":
        members["Metadata/plate_2.gcode.md5"] = b"0" * 32
    elif bad == "duplicate":
        members[mf.MODEL.lower()] = b"other"
    elif bad == "unsafe":
        members["3D/Objects/../../secret"] = b"no"
    elif bad == "other_gcode":
        members["Metadata/plate_3.gcode"] = TOOLPATH.encode()
    elif bad == "other_model":
        members["3D/second.model"] = b"<model/>"
    elif bad == "repeated_plate":
        members[mf.MODEL_SETTINGS] = members[mf.MODEL_SETTINGS].replace(b"</plate>", b"</plate><plate/>")
    elif bad == "other_plate":
        members[mf.MODEL_SETTINGS] = members[mf.MODEL_SETTINGS].replace(b'value="2"', b'value="3"')
    elif bad == "xml":
        members[mf.MODEL] = b"<!DOCTYPE model>" + members[mf.MODEL]
    elif bad == "geometry":
        members[mf.MODEL] = members[mf.MODEL].replace(b"</model>", b"<build/></model>")
    else:
        key = "_rels/.rels" if bad == "root_relationship" else preview._GCODE_RELS
        members[key] = members[key].replace(b'Target="/', b'Target="/wrong/')
    source, target = _write(tmp_path, members)
    with pytest.raises(ValueError):
        preview.write_preview(source, target)
    assert list(tmp_path.iterdir()) == [source]


@pytest.mark.parametrize("symlink", [False, True])
def test_previous_review_is_never_overwritten(tmp_path, symlink):
    source, target = _write(tmp_path, _members())
    original = source.read_bytes()
    if symlink:
        target.symlink_to(source)
    else:
        target.write_bytes(b"prior")
    with pytest.raises(FileExistsError):
        preview.write_preview(source, target)
    assert source.read_bytes() == original
    assert target.read_bytes() == (original if symlink else b"prior")
