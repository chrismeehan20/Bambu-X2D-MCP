"""Make a Studio Preview archive from a single, already-checked Studio CLI slice.

The CLI includes an editable model with the toolpath. Studio reopens that in Prepare.
Its own sliced-only export (SkipModel) keeps the model wrapper and plate records but
omits mesh resources, instances and assemblies. Never edit the print stream itself.
"""
from __future__ import annotations

import io
import re
import shutil
import tempfile
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

from . import threemf as mf, toolpath, workspace as ws

_SLICE = "Metadata/slice_info.config"
_GCODE_RELS = "Metadata/_rels/model_settings.config.rels"
_MODEL_TYPE = "http://schemas.microsoft.com/3dmanufacturing/2013/01/3dmodel"
_REL = f"{{{mf.NS_REL}}}"


def _xml(z: zipfile.ZipFile, name: str, tag: str) -> ET.Element:
    data = z.read(name)  # member sizes bounded by Project's metadata-only reader
    if b"<!DOCTYPE" in data or b"<!ENTITY" in data or b"\0" in data:
        raise ValueError("Unsupported XML in the Studio slice")
    root = ET.fromstring(data)
    if root.tag != tag:
        raise ValueError(f"Unexpected root in {name}")
    return root


def _plate(root: ET.Element) -> dict:
    plates = root.findall("plate")
    if len(plates) != 1:
        raise ValueError("Studio Preview requires a single plate")
    fields = plates[0].findall("metadata")
    values = {f.get("key"): f.get("value") for f in fields}
    if len(fields) != len(values):
        raise ValueError("Ambiguous Studio plate metadata")
    return values


def _wrappers(z, scan) -> dict[str, bytes]:
    names = set(z.namelist())
    if not {mf.MODEL, mf.MODEL_SETTINGS, mf.PROJECT_SETTINGS, _SLICE, _GCODE_RELS, "_rels/.rels", "[Content_Types].xml"} <= names:
        raise ValueError("Incomplete Studio slice")
    package = _xml(z, "_rels/.rels", _REL + "Relationships")
    models = [rel for rel in package if rel.get("Type") == _MODEL_TYPE]
    if (len(models) != 1 or models[0].tag != _REL + "Relationship" or models[0].get("Target") != "/" + mf.MODEL
            or models[0].get("TargetMode", "Internal") != "Internal"):
        raise ValueError("Ambiguous Studio model relationship")
    settings = _xml(z, mf.MODEL_SETTINGS, "config")
    plate = _plate(settings)
    index = _plate(_xml(z, _SLICE, "config")).get("index")
    if not re.fullmatch(r"[1-9][0-9]{0,2}", index or "") or int(index) > 256 or plate.get("plater_id") != index:
        raise ValueError("Ambiguous Studio plate number")
    path = f"Metadata/plate_{index}.gcode"
    check = path + ".md5"
    if (plate.get("gcode_file") != path or {n for n in names if mf._TOOLPATH.search(n)} != {path, check}
            or z.getinfo(check).file_size > 1024):
        raise ValueError("Ambiguous or missing Studio toolpath")
    rels = _xml(z, _GCODE_RELS, _REL + "Relationships")
    if (len(rels) != 1 or rels[0].tag != _REL + "Relationship" or rels[0].get("Target") != "/" + path
            or rels[0].get("Type") != mf.NS_BBS + "/gcode" or rels[0].get("TargetMode", "Internal") != "Internal"):
        raise ValueError("Ambiguous Studio toolpath relationship")
    read = scan(int(index))
    if read.problems() or read.md5 != z.read(check).decode("ascii").strip().lower():
        raise ValueError("Incomplete Studio toolpath or invalid checksum")

    model = _xml(z, mf.MODEL, mf.C + "model")
    for key in ("resources", "build"):
        elements = model.findall(mf.C + key)
        if len(elements) != 1:
            raise ValueError("Ambiguous Studio model wrapper")
        del elements[0][:]  # retain the build UUID and extension attributes
    for node in list(settings):
        if node.tag in ("object", "assemble"):
            settings.remove(node)
        elif node.tag == "plate":
            for instance in node.findall("model_instance"):
                node.remove(instance)
    # ElementTree drops namespace declarations used only inside metadata values.
    namespaces = {prefix for _, (prefix, _) in ET.iterparse(io.BytesIO(mf._xml_bytes(model)), events=["start-ns"])}
    for prefix, uri in (("BambuStudio", mf.NS_BBS), ("p", mf.NS_P)):
        if prefix not in namespaces:
            model.set("xmlns:" + prefix, uri)
    return {mf.MODEL: mf._xml_bytes(model), mf.MODEL_SETTINGS: mf._xml_bytes(settings)}


def write_preview(source: Path, destination: Path) -> None:
    """Convert a verified private snapshot. Never overwrite the source or a previous review."""
    with tempfile.TemporaryDirectory(dir=destination.parent) as tmp:
        staged = Path(tmp) / "preview.3mf"
        # Validate archive names, entry types, size limits and metadata.
        # Its editor normalizes gcode_file, so read the original members below.
        mf.Project(source, slice_only=True, metadata_only=True)
        with toolpath.scanner(source) as (z, scan):
            replacements = _wrappers(z, scan)
            with zipfile.ZipFile(staged, "x", zipfile.ZIP_DEFLATED) as out:
                for entry in z.infolist():
                    name = entry.filename
                    if name == mf.RELS or name.startswith("3D/Objects/"):
                        continue
                    if name != mf.MODEL and (name.casefold().startswith("3d/") or name.casefold().endswith(".model")):
                        raise ValueError("Unexpected Studio model member")
                    member = zipfile.ZipInfo(name, entry.date_time)
                    member.compress_type = zipfile.ZIP_DEFLATED
                    if name in replacements:
                        out.writestr(member, replacements[name])
                    else:
                        member.file_size = entry.file_size
                        with z.open(entry) as src, out.open(member, "w") as dst:
                            shutil.copyfileobj(src, dst, 1024 * 1024)
        toolpath.check_size(staged)
        ws.atomic_copy(staged, destination)
