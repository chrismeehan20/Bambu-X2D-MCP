"""Read and edit Bambu Studio project files (.3mf).

A Bambu .3mf is a zip containing:
  3D/3dmodel.model               wrapper objects (components) + build items (placement on the bed)
  3D/Objects/object_N.model      the actual meshes
  Metadata/model_settings.config per-object names/settings, parts (modifiers), plate membership
  Metadata/project_settings.config  the full printer+process+filament settings (JSON)

Only files inside our own workspace are ever written. Originals are copied in first.
"""
from __future__ import annotations

import hashlib
import io
import json
import math
import os
import re
import stat
import tempfile
import uuid
import xml.etree.ElementTree as ET
import zipfile
from array import array
from collections import OrderedDict
from collections.abc import Callable, Iterator
from threading import Lock
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

import numpy as np

from . import layer_gcode, toolpath

NS_CORE = "http://schemas.microsoft.com/3dmanufacturing/core/2015/02"
NS_P = "http://schemas.microsoft.com/3dmanufacturing/production/2015/06"
NS_BBS = "http://schemas.bambulab.com/package/2021"
NS_REL = "http://schemas.openxmlformats.org/package/2006/relationships"
ET.register_namespace("", NS_CORE)
ET.register_namespace("p", NS_P)
ET.register_namespace("BambuStudio", NS_BBS)

C = "{%s}" % NS_CORE
P = "{%s}" % NS_P

MODEL = "3D/3dmodel.model"
RELS = "3D/_rels/3dmodel.model.rels"
MODEL_SETTINGS = "Metadata/model_settings.config"
PROJECT_SETTINGS = "Metadata/project_settings.config"

DEFAULT_BED = (256.0, 256.0)  # used only if a project doesn't say
PLATE_GAP = 0.2  # Studio lays plates out on a grid, a fifth of a plate apart

# The X2D's two nozzles. In sliced projects they are numbered 1 and 2 (filament_map); on the printer's own
# status report the numbering is the other way round (see printer.py).
MAIN, AUX = 1, 2
NOZZLE_NAMES = {MAIN: "main", AUX: "auxiliary"}


def nozzle_number(name) -> int:
    n = str(name).strip().lower()
    if n in ("1", "main", "left", "direct", "direct drive"):
        return MAIN
    if n in ("2", "aux", "auxiliary", "right", "second", "bowden"):
        return AUX
    raise ValueError(f"Nozzle must be 'main' or 'auxiliary', not {name!r}")


def format_value(v) -> str:
    """Settings are stored as text; true/false are 1/0."""
    if isinstance(v, float) and not math.isfinite(v):
        raise ValueError("Settings must be finite")
    if v is None or isinstance(v, (dict, list)):
        raise ValueError("Expected a text, numeric or boolean setting")
    if isinstance(v, bool):
        return "1" if v else "0"
    if isinstance(v, float) and v.is_integer():
        return str(int(v))
    return str(v)


def _points(spec) -> list[tuple[float, float]]:
    """["0x0", "256x0", ...] or "0x0,256x0,..." -> [(0, 0), (256, 0), ...]"""
    items = spec.split(",") if isinstance(spec, str) else spec or []
    out = []
    for it in items:
        try:
            x, y = str(it).strip().split("x")
            out.append((float(x), float(y)))
        except ValueError:
            continue
    return out


# Filament settings whose names don't start with "filament_" (collected from Bambu's own presets and a project
# saved by Studio 2.9.2).
FILAMENT_KEYS = frozenset("""
activate_air_filtration additional_cooling_fan_speed
additional_fan_full_speed_layer chamber_temperatures circle_compensation_speed
close_additional_fan_first_x_layers close_fan_the_first_x_layers close_optional_fan_first_x_layers
complete_print_exhaust_fan_speed cool_plate_temp cool_plate_temp_initial_layer
cooling_perimeter_transition_distance cooling_slowdown_logic counter_coef_1 counter_coef_2 counter_coef_3
counter_limit_max counter_limit_min default_filament_colour diameter_limit during_print_exhaust_fan_speed
effect_plate_temp effect_plate_temp_initial_layer enable_overhang_bridge_fan enable_pressure_advance
eng_plate_temp eng_plate_temp_initial_layer fan_cooling_layer_time fan_max_speed fan_min_speed
fins_extrude_safe_temp first_x_layer_fan_speed first_x_layer_optional_fan_speed first_x_layer_part_fan_speed
full_fan_speed_layer hole_coef_1 hole_coef_2 hole_coef_3 hole_limit_max hole_limit_min hot_plate_temp
hot_plate_temp_initial_layer impact_strength_z ironing_fan_speed long_retractions_when_ec
min_temperature_when_ec no_slow_down_for_cooling_on_outwalls nozzle_temperature nozzle_temperature_initial_layer
nozzle_temperature_range_high nozzle_temperature_range_low optional_cooling_fan_speed
optional_fan_full_speed_layer overhang_fan_speed overhang_fan_threshold overhang_threshold_participating_cooling
override_process_overhang_speed pre_start_fan_time pressure_advance reduce_fan_stop_start_freq required_nozzle_HRC
retraction_distances_when_ec slow_down_for_layer_cooling slow_down_layer_time slow_down_min_speed
start_end_points supertack_plate_temp supertack_plate_temp_initial_layer temperature_vitrification
textured_plate_temp textured_plate_temp_initial_layer volumetric_speed_coefficients
""".split())


# ---------------------------------------------------------------- transforms
def parse_transform(s: str | None) -> np.ndarray:
    """3MF 'm00 m01 m02 m10 ... m32' (row-vector convention) -> 4x4 column-vector matrix."""
    if not s:
        return np.eye(4)
    v = [float(x) for x in s.split()]
    if len(v) != 12 or not all(map(math.isfinite, v)):
        raise ValueError("Invalid 3MF transform, expected 12 finite numbers")
    m = np.eye(4)
    # rows of 3MF matrix are basis vectors; transpose to column-vector form
    m[:3, 0] = v[0:3]
    m[:3, 1] = v[3:6]
    m[:3, 2] = v[6:9]
    m[:3, 3] = v[9:12]
    return m


def format_transform(m: np.ndarray) -> str:
    vals = list(m[:3, 0]) + list(m[:3, 1]) + list(m[:3, 2]) + list(m[:3, 3])
    return " ".join(_fmt(x) for x in vals)


def _fmt(x: float) -> str:
    if not math.isfinite(x):
        raise ValueError("3MF geometry must use finite numbers")
    if abs(x) < 1e-9:
        x = 0.0
    s = f"{x:.7f}".rstrip("0").rstrip(".")
    return s if s not in ("-0", "") else "0"


def rot_matrix(axis: str, deg: float) -> np.ndarray:
    a = math.radians(deg)
    c, s = math.cos(a), math.sin(a)
    m = np.eye(4)
    if axis == "x":
        m[1:3, 1:3] = [[c, -s], [s, c]]
    elif axis == "y":
        m[0, 0], m[0, 2], m[2, 0], m[2, 2] = c, s, -s, c
    elif axis == "z":
        m[0:2, 0:2] = [[c, -s], [s, c]]
    else:
        raise ValueError("axis must be x, y or z")
    return m


def translate(dx=0.0, dy=0.0, dz=0.0) -> np.ndarray:
    m = np.eye(4)
    m[:3, 3] = [dx, dy, dz]
    return m


# ---------------------------------------------------------------- mesh parse
@dataclass
class Mesh:
    vertices: np.ndarray
    triangles: np.ndarray
    paint_counts: dict[str, int] = field(default_factory=dict)


def parse_meshes(data: bytes) -> dict[str, Mesh]:
    """Parse XML attributes independent of order, whitespace, quote style and tag form.

    Discard elements as we go. Keeping Python dictionaries for millions of
    triangles would cost several times the size of the source file.
    """
    out: dict[str, Mesh] = {}
    verts, tris = array("d"), array("q")
    oid = None
    for event, elem in ET.iterparse(io.BytesIO(data), events=("start", "end")):
        if event == "start":
            if elem.tag == C + "object":
                oid = elem.get("id")
                if not oid or not oid.isdigit() or oid in out:
                    raise ValueError("Missing or duplicate 3MF mesh id")
                verts, tris = array("d"), array("q")
                counts = {"enforced": 0, "blocked": 0, "partial": 0}
            continue
        if elem.tag == C + "vertex":
            verts.extend(float(elem.attrib[k]) for k in ("x", "y", "z"))
        elif elem.tag == C + "triangle":
            tris.extend(int(elem.attrib[k]) for k in ("v1", "v2", "v3"))
            if val := elem.get("paint_supports"):
                counts[{"4": "enforced", "8": "blocked"}.get(val, "partial")] += 1
        elif elem.tag == C + "mesh":
            vertices = np.frombuffer(verts, dtype=np.float64).reshape(-1, 3)
            triangles = np.frombuffer(tris, dtype=np.int64).reshape(-1, 3)
            if not oid or not len(vertices) or not len(triangles) or not np.isfinite(vertices).all():
                raise ValueError(f"Missing or invalid geometry for 3MF mesh {oid}")
            if triangles.min() < 0 or triangles.max() >= len(vertices):
                raise ValueError(f"Triangle references a missing vertex in 3MF mesh {oid}")
            out[oid] = Mesh(vertices, triangles, counts)
        elem.clear()
    return out


# Cache by member contents so edits cannot reuse geometry from a stale file.
_GLOBAL_MESHES: OrderedDict[bytes, dict[str, Mesh]] = OrderedDict()
_MESH_LOCK = Lock()


def _cached_meshes(data: bytes) -> dict[str, Mesh]:
    key = hashlib.blake2b(data, digest_size=16).digest()
    with _MESH_LOCK:
        if key in _GLOBAL_MESHES:
            _GLOBAL_MESHES.move_to_end(key)
            return _GLOBAL_MESHES[key]
    meshes = parse_meshes(data)
    if len(data) <= 64 * 1024 * 1024:
        with _MESH_LOCK:
            _GLOBAL_MESHES[key] = meshes
            while len(_GLOBAL_MESHES) > 4:
                _GLOBAL_MESHES.popitem(last=False)
    return meshes


# ---------------------------------------------------------------- project
@dataclass
class ObjectInfo:
    id: str
    name: str
    item_transform: np.ndarray
    components: list[tuple[str, str, np.ndarray]]  # (path, sub-object id, transform)
    plate: int | None
    settings: dict[str, str] = field(default_factory=dict)
    parts: list[dict] = field(default_factory=list)
    instance_id: str = "0"
    printable: bool = True
    identify_id: str | None = None


# Projects are edited in memory. Bound both the ZIP and the expanded copy
# before reading members. Meshes are streamed, config documents use a DOM.
_MAX_MEMBERS = 4096
_MAX_PROJECT = 512 * 1024 * 1024
_MAX_CONFIG = 16 * 1024 * 1024
_TOOLPATH = re.compile(r"\.(?:gcode|bgcode)(?:\.|$)", re.I)
_ONLY_SLICE = ("This file holds only a finished slice, not the model, so it can't be edited. inspect_sliced_file shows and "
               "checks it, and open_sliced_file opens it in Studio. With the original model file, new_project can use this "
               "file's settings (settings_from).")
OLD_SLICE_NOTE = "Left out an old slice stored in the file. Slice this project again."
_PREVIEW = re.compile(r"metadata/(?:plate_(?:no_light_)?|pick_|top_)\d+(?:_small)?\.(?:png|json)$", re.I)


# Heights where Studio pauses, or switches filament or colour. Studio itself writes the printer's own pause command
# for these. Only "custom G-code" entries carry commands of their own (see layer_gcode.py).
LAYER_EVENTS = "Metadata/custom_gcode_per_layer.xml"
COLOUR_CHANGE, PAUSE, FILAMENT_CHANGE, TEMPLATE, CUSTOM = range(5)
EVENT_NAMES = {COLOUR_CHANGE: "colour change", PAUSE: "pause", FILAMENT_CHANGE: "filament change",
               TEMPLATE: "printer template", CUSTOM: "custom G-code"}
_OLD_EVENT_CODES = {"M600": COLOUR_CHANGE, "M601": PAUSE, "M400 U1": PAUSE, "tool_change": FILAMENT_CHANGE}
_EVENT_MODES = ("SingleExtruder", "MultiAsSingle", "MultiExtruder")
_QUOTED = re.compile(rb""""[^"]*"|'[^']*'""")
_XML_TAG = re.compile(rb"""<(?:[^"'>]|"[^"]*"|'[^']*')*>""")


def _clean_events(data: bytes, drop_custom: bool) -> tuple[bytes | None, list[str]]:
    """Rebuild the layer-event file from its checked values, so what is shown to the user is exactly what Studio reads.

    With `drop_custom`, custom G-code that would need approval is left out."""
    # Studio writes line breaks into attributes as they are. A standard XML reader turns those into spaces, which would
    # join several commands into one, so protect them first.
    data = _XML_TAG.sub(lambda tag: _QUOTED.sub(lambda v: re.sub(rb"\r\n?|\n", b"&#10;", v[0]), tag[0]), data)
    root = ET.fromstring(data)
    if root.tag != "custom_gcodes_per_layer":
        return None, []
    out = ET.Element("custom_gcodes_per_layer")
    dropped, seen, total, custom_bytes = [], 0, 0, 0
    plate_ids = set()
    for i, plate in enumerate(root.findall("plate"), 1):
        info = plate.find("plate_info")
        number = info.get("id") if info is not None else str(i)
        if (len(plate.findall("plate_info")) > 1 or not re.fullmatch(r"[0-9]{1,3}", number or "")
                or not 1 <= int(number) <= 256 or int(number) in plate_ids):
            raise ValueError("Duplicate or invalid plate number for layer events")
        number = str(int(number))
        plate_ids.add(int(number))
        rows = []
        custom_heights = set()
        for layer in plate.findall("layer"):
            code = (layer.get("gcode") or "").strip()
            try:
                z, slot = float(layer.get("top_z")), int(layer.get("extruder") or 1)
                kind = layer.get("type")
                old_format = kind is None
                kind = _OLD_EVENT_CODES.get(code, CUSTOM) if old_format else int(kind)
            except (TypeError, ValueError):
                raise ValueError("A layer pause or filament change in this file is damaged. Remove it in Studio.") from None
            if not math.isfinite(z) or not 0 <= z <= 10000 or not 0 <= slot <= 256:
                raise ValueError("A layer pause or filament change in this file has an impossible height or slot.")
            extra = ""
            if kind == PAUSE:  # the message Studio shows
                extra = re.sub(r"[^\w .,!?'()-]+", " ", layer.get("extra") or "")[:100]
            elif kind not in EVENT_NAMES or kind == CUSTOM:  # Studio inserts the text of any kind it doesn't know, too
                text = code if old_format else layer.get("extra") or ""
                custom_bytes += len(text.encode())
                if custom_bytes > toolpath.MAX_CUSTOM_BYTES:
                    raise ValueError("Too much custom G-code to review. Check it in Studio first.")
                lines = layer_gcode.commands(text)
                kind, total = CUSTOM, total + len(lines)
                if total > layer_gcode.MAX_LINES:
                    raise ValueError(f"This file runs more than {layer_gcode.MAX_LINES} lines of custom G-code. That's too much "
                                     "to review here. Look at it in Studio.")
                if not lines:
                    continue
                if layer_gcode.is_pause(lines):
                    kind = PAUSE
                elif drop_custom and not layer_gcode.harmless(lines):
                    dropped.append(f"{layer_gcode.height_text(z)} mm")
                    continue
                else:
                    if f"{z:.7g}" in custom_heights:
                        raise ValueError("Combine duplicate custom G-code events at the same height into one in Studio.")
                    custom_heights.add(f"{z:.7g}")
                    extra = "\n".join(lines)
            colour = layer.get("color") or ""
            rows.append({"top_z": f"{z:.7g}", "type": str(kind), "extruder": str(slot),
                         "color": colour if re.fullmatch(r"#[0-9A-Fa-f]{6}(?:[0-9A-Fa-f]{2})?", colour) else "",
                         "extra": extra, "gcode": "tool_change" if kind == FILAMENT_CHANGE else ""})
            if seen + len(rows) > toolpath.MAX_EVENTS:
                raise ValueError("Too many layer events to review. Check this file in Studio.")
        if not rows:
            continue
        seen += len(rows)
        target = ET.SubElement(out, "plate")
        ET.SubElement(target, "plate_info", id=number)
        for row in rows:
            ET.SubElement(target, "layer", row)
        mode = plate.find("mode")
        mode = mode.get("value") if mode is not None else None
        ET.SubElement(target, "mode", value=mode if mode in _EVENT_MODES else "MultiAsSingle")
    notes = [f"Left out the custom G-code at {', '.join(dropped)}."] if dropped else []
    return (_xml_bytes(out) if seen else None), notes


def _read_archive(path: Path, *, model_only: bool = False, drop_custom: bool = False,
                  slice_only: bool = False, metadata_only: bool = False) -> tuple[dict[str, bytes], list[str]]:
    """The archive's checked contents, without any old toolpath, and what was left out. `slice_only`: a file with nothing
    but a finished slice is fine too."""
    if slice_only:
        toolpath.check_size(path)
    elif path.stat().st_size > _MAX_PROJECT:
        raise ValueError("3MF archive exceeds 512 MiB")
    notes: list[str] = []
    old_slice = False
    with zipfile.ZipFile(path) as z:
        members = z.infolist()
        if metadata_only and sum(m.file_size for m in members) > toolpath.MAX_UNPACKED:
            raise ValueError("Sliced 3MF exceeds 4 GiB unpacked")
        # Old toolpaths are never read, so they don't count towards the limit either.
        kept = [m for m in members if not _TOOLPATH.search(m.filename)]
        old_slice = len(kept) != len(members)
        if metadata_only:
            # Keep the small model wrapper so has_model() can still distinguish an editable project.
            keys = {k.casefold() for k in (MODEL, MODEL_SETTINGS, PROJECT_SETTINGS, LAYER_EVENTS, "Metadata/slice_info.config")}
            kept = [m for m in kept if m.filename.casefold() in keys]
        if len(members) > _MAX_MEMBERS or sum(m.file_size for m in kept) > _MAX_PROJECT:
            raise ValueError("3MF exceeds 4096 files or 512 MiB unpacked")
        names = set()
        for member in members:
            name = member.filename
            key = name.casefold()
            if (key in names or not name or name != member.orig_filename or name.startswith("/") or
                    str(PurePosixPath(name)) != name.rstrip("/") or re.match(r"^[A-Za-z]:", name) or
                    "\\" in name or ".." in PurePosixPath(name).parts or
                    stat.S_ISLNK(member.external_attr >> 16) or member.flag_bits & 1):
                raise ValueError("Unsafe, encrypted or duplicate 3MF archive entry")
            names.add(key)
            config = key.endswith((".config", ".xml", ".rels", ".json"))
            if (config or (not model_only and key == MODEL.casefold())) and member.file_size > _MAX_CONFIG:
                raise ValueError("3MF configuration exceeds 16 MiB")
        files = {}
        for member in kept:
            name = member.filename
            key = name.casefold()
            data = z.read(member)
            if key.endswith((".config", ".model", ".xml", ".rels")):
                if b"<!DOCTYPE" in data or b"<!ENTITY" in data or b"\0" in data:
                    raise ValueError("Unsupported XML declaration or encoding in 3MF")
            if key == LAYER_EVENTS.casefold():
                clean, left_out = _clean_events(data, drop_custom)
                notes += left_out
                if clean is None:
                    continue
                name, data = LAYER_EVENTS, clean
            elif "custom_gcode" in key or "custom-gcode" in key:
                continue  # another program's file, which Studio doesn't read
            if key == "metadata/slice_info.config":
                root = ET.fromstring(data)
                plates = root.findall("plate")
                if plates:
                    old_slice = True
                    for plate in plates:
                        root.remove(plate)
                    data = _xml_bytes(root)
            if key == PROJECT_SETTINGS.casefold():
                settings = json.loads(data)
                if not isinstance(settings, dict):
                    raise ValueError("Invalid project settings")
                scripts = settings.get("post_process")
                if any(str(v).strip() for v in (scripts if isinstance(scripts, list) else [scripts or ""])):
                    raise ValueError("Remove post-processing scripts in Studio before importing this project")
            if key == MODEL_SETTINGS.casefold():
                root = ET.fromstring(data)
                changed = False
                for m in root.iter("metadata"):
                    k = m.get("key", "").strip().lower()
                    if k == "gcode_file":
                        if m.get("value", "").strip():
                            m.set("value", "")
                            old_slice = changed = True
                    elif k not in {"filament_map_mode", "filament_maps", "filament_map"} and Project.is_protected_setting(k):
                        raise ValueError(f"Unsupported machine or script override {k!r}. Remove it in Studio first.")
                if changed:
                    data = _xml_bytes(root)
            if key.endswith(".rels") and re.search(rb"\.b?gcode\b", data, re.I):
                root = ET.fromstring(data)
                for rel in [r for r in root if _TOOLPATH.search(r.get("Target", ""))]:
                    root.remove(rel)
                if not len(root):
                    continue
                data = _rel_bytes(root)
            files[name] = data
    if old_slice:
        if not slice_only and (MODEL not in files or ET.fromstring(files[MODEL]).find(f"{C}build/{C}item") is None):
            raise ValueError(_ONLY_SLICE)
        notes.append(OLD_SLICE_NOTE)
    return files, notes


def clean_model(path: Path, folder: Path, settings: Callable[[], dict] | None = None) -> tuple[Path, list[str]]:
    """A checked private copy of the model, with old slices and unapproved custom G-code removed.

    If it's a whole project, `settings` supplies the ones to put in the copy. Studio's command line keeps the filament
    slots of a project it loads, and fails or miscounts when they differ from the presets it is given."""
    files, notes = _read_archive(Path(path), model_only=True, drop_custom=True)
    replace = settings is not None and PROJECT_SETTINGS in files
    if replace:
        files[PROJECT_SETTINGS] = json.dumps(settings(), indent=4, allow_nan=False).encode()
        files.pop("Metadata/filament_sequence.json", None)
    out = Path(folder) / Path(path).name
    if out.resolve() == Path(path).resolve():
        raise ValueError("The private model copy needs a separate directory")
    # Even an empty event list can mean that unsafe input was removed. Hand Studio the bytes we checked.
    _write_archive(files, out)
    return out, notes


def _write_archive(files: dict[str, bytes], path: Path) -> None:
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
        for n in sorted(files, key=lambda n: (n != "[Content_Types].xml", n)):
            z.writestr(n, files[n], compresslevel=4 if len(files[n]) > 1_000_000 else 6)


class Project:
    @staticmethod
    def check_archive(path: Path) -> None:
        """Apply the same checks to a raw 3MF model, without changing it."""
        _read_archive(Path(path), model_only=True)

    def __init__(self, path: Path, *, drop_custom: bool = False, slice_only: bool = False, metadata_only: bool = False):
        self.path = Path(path)
        if metadata_only and not slice_only:
            raise ValueError("Metadata-only reads require slice_only=True")
        self._metadata_only = metadata_only
        # What was left out on reading (an old slice, custom G-code). Saving makes that permanent.
        self.files, self.cleaned = _read_archive(self.path, drop_custom=drop_custom, slice_only=slice_only,
                                                 metadata_only=metadata_only)
        self.model = ET.fromstring(self.files[MODEL]) if MODEL in self.files or not slice_only else ET.Element(C + "model")
        self.msettings = ET.fromstring(self.files[MODEL_SETTINGS]) if MODEL_SETTINGS in self.files else ET.Element("config")
        self.settings: dict = json.loads(self.files[PROJECT_SETTINGS]) if PROJECT_SETTINGS in self.files else {}
        if not isinstance(self.settings, dict):
            raise ValueError("Missing or invalid 3MF settings")
        self._mesh_cache: dict[str, dict[str, Mesh]] = {}

    # ------------------------------------------------------------ save
    def _drop_previews(self) -> None:
        """A thumbnail from the last layout must not be shown for a new revision."""
        removed = {k for k in self.files if _PREVIEW.fullmatch(k)}
        if not removed:
            return
        for k in removed:
            del self.files[k]
        for pl in self.msettings.findall("plate"):
            for md in pl.findall("metadata"):
                if md.get("value", "").lstrip("/") in removed:
                    pl.remove(md)
        for md in self.model.findall(C + "metadata"):
            if (md.text or "").lstrip("/") in removed:
                self.model.remove(md)
        for name, data in self.files.items():
            if not name.endswith(".rels"):
                continue
            root = ET.fromstring(data)
            changes = [r for r in root if r.get("Target", "").lstrip("/") in removed]
            for rel in changes:
                root.remove(rel)
            if changes:
                self.files[name] = _rel_bytes(root)

    def save(self, path: Path | None = None) -> Path:
        if self._metadata_only:
            raise ValueError("A metadata-only project cannot be saved")
        path = Path(path or self.path)
        self._drop_previews()
        self.files[MODEL] = _xml_bytes(self.model)
        self.files[MODEL_SETTINGS] = _xml_bytes(self.msettings)
        self.files[PROJECT_SETTINGS] = json.dumps(self.settings, indent=4, allow_nan=False).encode()
        if max(len(self.files[k]) for k in (MODEL, MODEL_SETTINGS, PROJECT_SETTINGS)) > _MAX_CONFIG:
            raise ValueError("3MF configuration exceeds 16 MiB")
        if len(self.files) > _MAX_MEMBERS or sum(map(len, self.files.values())) > _MAX_PROJECT:
            raise ValueError("3MF exceeds 4096 files or 512 MiB unpacked")
        try:
            # ElementTree can serialize forbidden control characters in user-supplied text.
            for key in (MODEL, MODEL_SETTINGS):
                ET.fromstring(self.files[key])
        except ET.ParseError as exc:
            raise ValueError("3MF metadata contains invalid XML characters") from exc
        temp = tempfile.NamedTemporaryFile(prefix=".project-", suffix=".3mf", dir=path.parent, delete=False)
        try:
            with temp:
                _write_archive(self.files, temp)
            if os.stat(temp.name).st_size > _MAX_PROJECT:
                raise ValueError("3MF archive exceeds 512 MiB")
            os.replace(temp.name, path)
        finally:
            Path(temp.name).unlink(missing_ok=True)
        self.path = path
        return path

    # ------------------------------------------------------------ printer geometry
    @property
    def printer(self) -> str:
        v = self.settings.get("printer_settings_id")
        return str(v[0] if isinstance(v, list) and v else v or "")

    @property
    def bed(self) -> tuple[float, float]:
        pts = _points(self.settings.get("printable_area"))
        if not pts:
            return DEFAULT_BED
        return max(x for x, _ in pts) - min(x for x, _ in pts), max(y for _, y in pts) - min(y for _, y in pts)

    @property
    def nozzle_count(self) -> int:
        d = self.settings.get("nozzle_diameter")
        return len(d) if isinstance(d, list) and d else 1

    def nozzle_area(self, nozzle: int) -> tuple[float, float, float, float]:
        """(x0, y0, x1, y1) one nozzle can reach. On the X2D the auxiliary one misses a strip on the left."""
        areas = self.settings.get("extruder_printable_area") or []
        pts = _points(areas[nozzle - 1]) if len(areas) >= nozzle else []
        if not pts:
            return 0.0, 0.0, *self.bed
        xs, ys = [x for x, _ in pts], [y for _, y in pts]
        return min(xs), min(ys), max(xs), max(ys)

    def nozzle_height(self, nozzle: int) -> float:
        h = self.settings.get("extruder_printable_height") or []
        v = h[nozzle - 1] if len(h) >= nozzle else self.settings.get("printable_height", 256)
        return float(v)

    def shared_area(self) -> tuple[float, float, float, float]:
        """The part of the bed every nozzle can reach (where a prime tower has to stand)."""
        a = [self.nozzle_area(n) for n in range(1, self.nozzle_count + 1)]
        return max(x[0] for x in a), max(x[1] for x in a), min(x[2] for x in a), min(x[3] for x in a)

    def plate_origin(self, plate: int | None) -> tuple[float, float]:
        """Where plate N starts in the project's coordinates. Studio puts plates on a grid: ceil(sqrt(n)) or so
        columns, each row below the last. Plate 1 is always at 0, 0."""
        if not plate or plate <= 1:
            return 0.0, 0.0
        n = self.plate_count()
        root = math.sqrt(n)
        cols = int(root + 0.5)
        if root > cols:
            cols += 1
        row, col = divmod(plate - 1, max(cols, 1))
        bx, by = self.bed
        return col * bx * (1 + PLATE_GAP), -row * by * (1 + PLATE_GAP)

    # ------------------------------------------------------------ filaments and nozzles
    def filament_count(self) -> int:
        f = self.settings.get("filament_settings_id")
        return max(1, len(f)) if isinstance(f, list) else 1

    def _plates(self) -> dict[int, ET.Element]:
        out = {}
        for i, pl in enumerate(self.msettings.findall("plate"), 1):
            pid = next((int(m.get("value")) for m in pl.findall("metadata") if m.get("key") == "plater_id"), i)
            if pid < 1 or pid in out or pid > 256:
                raise ValueError("Missing, duplicated or out-of-range plate number")
            out[pid] = pl
        return out

    def _plate_options(self, plate: int | None) -> dict[str, str]:
        if plate is None:
            return {}
        pl = self._plates().get(plate)
        if pl is None:
            raise ValueError(f"No plate {plate}")
        return {m.get("key"): m.get("value", "") for m in pl.findall("metadata")}

    def filament_map_mode(self, plate: int | None = None) -> str:
        return self._plate_options(plate).get("filament_map_mode") or self.settings.get("filament_map_mode") or "Manual"

    def auto_nozzles(self, plate: int | None = None) -> bool:
        return self.filament_map_mode(plate).lower().startswith("auto")

    def filament_nozzles(self, plate: int | None = None) -> list[int]:
        """One-based nozzle IDs for a plate, or the project defaults if omitted.

        In automatic mode these are only hints. The output of the slicer decides.
        """
        raw = self._plate_options(plate).get("filament_maps") or self.settings.get("filament_map") or []
        if isinstance(raw, str):
            raw = re.split(r"[,;\s]+", raw.strip())
        n = self.filament_count()
        values = [int(v) for v in raw]
        if self.auto_nozzles(plate):
            return [(v if 1 <= v <= self.nozzle_count else MAIN) for v in (values + [MAIN] * n)[:n]]
        if values and (len(values) != n or any(not 1 <= v <= self.nozzle_count for v in values)):
            raise ValueError(f"Invalid manual nozzle map for plate {plate or 'defaults'}. Set nozzle assignments first.")
        return values or [MAIN] * n

    def _write_map(self, plate: int | None, mode: str, maps: list[int]) -> None:
        if len(maps) != self.filament_count():
            raise ValueError(f"This project has {self.filament_count()} filament(s); give one nozzle for each")
        if any(not 1 <= z <= self.nozzle_count for z in maps):
            raise ValueError(f"{self.printer} has {self.nozzle_count} nozzle(s)")
        if plate is None:
            self.settings["filament_map_mode"] = mode
            self.settings["filament_map"] = [str(m) for m in maps]
            return
        pl = self._plates()[plate]
        for m in pl.findall("metadata"):
            if m.get("key") in ("filament_map_mode", "filament_maps"):
                pl.remove(m)
        at = len(pl.findall("metadata"))
        pl.insert(at, ET.Element("metadata", {"key": "filament_map_mode", "value": mode}))
        if not mode.lower().startswith("auto"):
            pl.insert(at + 1, ET.Element("metadata", {"key": "filament_maps", "value": " ".join(map(str, maps))}))

    def set_filament_nozzles(self, nozzles: list[int] | None) -> None:
        """Explicitly pin all plates to one mapping, or let the slicer choose."""
        mode = "Auto For Flush" if nozzles is None else "Manual"
        maps = [MAIN] * self.filament_count() if nozzles is None else list(nozzles)
        for pid in (None, *self._plates()):
            self._write_map(pid, mode, maps)

    def restore_nozzle_maps(self, source: "Project", overrides: dict[int, int] | None = None) -> None:
        """Retain each plate's assignments on preset changes. Overrides are 1-based."""
        n = self.filament_count()
        if overrides and any(not 1 <= k <= n for k in overrides):
            raise ValueError("Nozzle override refers to a non-existent filament slot")
        if self._plates().keys() != source._plates().keys():
            raise ValueError("The plate list changed. Cannot safely transfer the nozzle assignments.")
        for pid in (None, *self._plates()):
            mode = "Manual" if overrides else source.filament_map_mode(pid)
            maps = (source.filament_nozzles(pid) + [MAIN] * n)[:n]
            for slot, nozzle in (overrides or {}).items():
                maps[slot - 1] = nozzle
            self._write_map(pid, mode, maps)

    # Settings of an object or part that name one of the project's filaments.
    FILAMENT_REFS = ("extruder", "support_filament", "support_interface_filament", "wall_filament",
                     "sparse_infill_filament", "solid_infill_filament")

    def painted_filaments(self) -> set[int]:
        """The filament slots used by Studio's colour painting, read from the paint itself.
        Each hex digit, from the last to the first, is either a split triangle (low two bits set) or a painted piece: its
        high two bits are the slot, and 3 there means that the next digit holds the slot minus 3."""
        out: set[int] = set()
        codes = {code for name, data in self.files.items() if name.lower().endswith(".model")
                 for code in re.findall(rb"(?:paint_color|mmu_segmentation)\s*=\s*[\"']([0-9A-Fa-f]+)[\"']", data)}
        for code in codes:
            digits = iter(int(chr(c), 16) for c in reversed(code))
            for d in digits:
                if d & 3:
                    continue
                slot = d >> 2
                if slot == 3:
                    extra = next(digits, 0)
                    slot += extra
                    while extra == 15:
                        extra = next(digits, 0)
                        slot += extra
                out.add(slot)
        return out - {0}

    def filament_refs(self, obj_id: str | None = None) -> set[int]:
        """Filament slots that objects and their parts name explicitly (an object without one prints in slot 1)."""
        out = set()
        for ms in self.msettings.findall("object"):
            if obj_id is not None and ms.get("id") != obj_id:
                continue
            own = [int(m.get("value") or 0) for m in ms.findall("metadata") if m.get("key") == "extruder"]
            out.add(max(1, *own) if own else 1)
            out |= {int(m.get("value")) for m in ms.iter("metadata") if m.get("key") in self.FILAMENT_REFS
                    and (m.get("value") or "").isdigit() and int(m.get("value"))}
        return out

    def remap_filaments(self, slots: dict[int, int]) -> None:
        """Point every object and part to other filament slots."""
        if all(a == b for a, b in slots.items()):
            return
        if any(slots.get(n) != n for n in self.painted_filaments()):
            raise ValueError("This model is painted in several filaments, and paint can't be moved to other slots here. Give the "
                             "project the same filaments in the same order, or remap the paint in Studio.")
        for ms in self.msettings.findall("object"):
            if not any(m.get("key") == "extruder" for m in ms.findall("metadata")):
                ms.insert(0, ET.Element("metadata", key="extruder", value="1"))
            for m in ms.iter("metadata"):
                if m.get("key") in self.FILAMENT_REFS and (m.get("value") or "").isdigit() and int(m.get("value")):
                    m.set("value", str(slots[int(m.get("value"))]))

    def has_painted_filaments(self) -> bool:
        """Paint encodings may refer to otherwise unused slots."""
        return any(b"paint_color" in data or b"mmu_segmentation" in data
                   for name, data in self.files.items() if name.lower().endswith(".model"))

    def declare_nozzles(self, flow: list[str] | None = None) -> None:
        """State which hotend is fitted on each side. Projects made on the command line leave this empty, and
        Studio's slicer then stops with "No valid nozzle found"."""
        n = self.nozzle_count
        if n < 2 and not flow:
            return
        cur = self.settings.get("nozzle_volume_type") or []
        flow = flow or [(cur[i] if i < len(cur) and cur[i] else "Standard") for i in range(n)]
        if len(flow) != n or any(f not in ("Standard", "High Flow", "E3D High Flow") for f in flow):
            raise ValueError("Specify one supported hotend type for each nozzle")
        stats = [f"{f}#1" for f in flow]
        self.settings.update({
            "nozzle_volume_type": list(flow), "extruder_nozzle_stats": stats, "extruder_nozzle_stats_new": list(stats),
            "extruder_nozzle_count": ["1"] * n, "extruder_nozzle_volume_type": list(flow),
            "extruder_nozzle_diameter": [str(d) for d in self.settings["nozzle_diameter"]],
            "extruder_nozzle_slot": [str(i) for i in range(n)]})

    def fill_filament_lists(self) -> None:
        """Give every filament setting one entry per filament, as Studio writes it. The command line lists settings
        left at their default only once, and then "change this for filament 2" would have nowhere to go."""
        n = self.filament_count()
        for k, v in self.settings.items():
            if n > 1 and isinstance(v, list) and len(v) == 1 and self._is_filament_key(k):
                self.settings[k] = v * n

    def has_model(self) -> bool:
        return self.model.find(f"{C}build/{C}item") is not None

    def layer_events(self, plate: int | None = None) -> list[dict]:
        """Pauses, colour changes and filament changes set at a height in Studio."""
        if LAYER_EVENTS not in self.files:
            return []
        out = []
        for pl in ET.fromstring(self.files[LAYER_EVENTS]).findall("plate"):
            number = int(pl.find("plate_info").get("id"))
            if plate and number != plate:
                continue
            for layer in pl.findall("layer"):
                kind = int(layer.get("type"))
                row = {"plate": number, "height_mm": float(layer.get("top_z")), "event": EVENT_NAMES[kind]}
                if kind == FILAMENT_CHANGE:
                    row["to_filament"] = int(layer.get("extruder"))
                if kind == CUSTOM:
                    lines = layer.get("extra").split("\n")
                    row["commands"] = [{"command": c, "does": layer_gcode.explain(c)} for c in lines]
                    if not layer_gcode.harmless(lines):
                        row["approve_with"] = layer_gcode.approval(number, row["height_mm"], lines)
                elif layer.get("extra"):
                    row["message"] = layer.get("extra")
                out.append(row)
        return out

    def edit_layer_events(self, plate: int, add: list[float], remove: list[float], message: str) -> list[dict]:
        """Add pauses and take away whatever is at the given heights. Returns what was removed."""
        if plate not in self._plates():
            raise ValueError(f"No plate {plate}")
        root = ET.fromstring(self.files[LAYER_EVENTS]) if LAYER_EVENTS in self.files else ET.Element("custom_gcodes_per_layer")
        target = next((pl for pl in root.findall("plate") if pl.find("plate_info").get("id") == str(plate)), None)
        if target is None:
            target = ET.SubElement(root, "plate")
            ET.SubElement(target, "plate_info", id=str(plate))
            ET.SubElement(target, "mode", value="MultiAsSingle")
        gone = [e for e in self.layer_events(plate) if any(abs(e["height_mm"] - z) < 0.005 for z in remove)]
        layers = [x for x in target.findall("layer")]
        for x in layers:
            target.remove(x)
        layers = [x for x in layers if not any(abs(float(x.get("top_z")) - z) < 0.005 for z in remove)]
        for z in add:
            if any(x.get("type") == str(PAUSE) and abs(float(x.get("top_z")) - z) < 0.005 for x in layers):
                continue
            layers.append(ET.Element("layer", {"top_z": f"{z:.7g}", "type": str(PAUSE), "extruder": "1", "color": "",
                                               "extra": message, "gcode": ""}))
        for i, x in enumerate(sorted(layers, key=lambda x: float(x.get("top_z")))):
            target.insert(1 + i, x)
        data, _ = _clean_events(_xml_bytes(root), False)
        self.files.pop(LAYER_EVENTS, None)
        if data:
            self.files[LAYER_EVENTS] = data
        return gone

    def copy_layer_events(self, other: "Project") -> None:
        """Take over another file's pauses, colour and filament changes, but no custom G-code."""
        root = ET.fromstring(other.files[LAYER_EVENTS])
        for pl in list(root.findall("plate")):
            for layer in [x for x in pl.findall("layer") if x.get("type") == str(CUSTOM)]:
                pl.remove(layer)
            if pl.find("layer") is None:
                root.remove(pl)
        self.files[LAYER_EVENTS] = _xml_bytes(root)

    def filaments_used(self, plate: int | None = None) -> set[int]:
        """Filament slots (1-based) the objects ask for, including support and per-part filaments."""
        used: set[int] = set()
        for o in self.objects():
            if not o.printable or (plate and o.plate != plate):
                continue
            used.add(max(1, int(o.settings.get("extruder") or 1)))
            ms = self._ms_object(o.id)
            for pt in ms.findall("part") if ms is not None else []:
                for m in pt.findall("metadata"):
                    if m.get("key") == "extruder" and (m.get("value") or "0").isdigit() and int(m.get("value")):
                        used.add(int(m.get("value")))
            src = {**self.settings, **o.settings}
            for k in ("wall_filament", "sparse_infill_filament", "solid_infill_filament"):
                if int(src.get(k) or 0):
                    used.add(int(src[k]))
            if str(src.get("enable_support")) == "1":
                for k in ("support_filament", "support_interface_filament"):
                    if str(src.get(k) or "0").isdigit() and int(src.get(k) or 0):
                        used.add(int(src[k]))
        if used:  # a filament change at a height brings in another slot
            used |= {e["to_filament"] for e in self.layer_events(plate) if e.get("to_filament")}
        return used

    # ------------------------------------------------------------ placement repairs
    def put_on_plate(self) -> list[str]:
        """Studio's arrange leaves a margin, so a part nearly as big as the bed (a 252 mm panel on a 256 mm
        plate) gets pushed off it. If such a part is alone and fits, centre it. Returns the names moved."""
        objs = self.objects()
        if len(objs) != 1:
            return []
        o = objs[0]
        lo, hi = self.bbox(o)
        bx, by = self.bed
        ox, oy = self.plate_origin(o.plate)
        inside = lo[0] >= ox - 0.01 and lo[1] >= oy - 0.01 and hi[0] <= ox + bx + 0.01 and hi[1] <= oy + by + 0.01
        if (inside and o.plate) or hi[0] - lo[0] > bx or hi[1] - lo[1] > by:
            return []
        if o.plate is None:
            self._add_to_plate(o.id, 1)
        c = (lo + hi) / 2
        self.apply_world(o.id, translate(ox + bx / 2 - c[0], oy + by / 2 - c[1], 0))
        return [o.name]

    def place_prime_tower(self, plate: int = 1, size: float = 45.0, gap: float = 5.0) -> dict | None:
        """Make sure the prime tower stands where both nozzles reach and clear of the parts. Returns what was
        done, or None if there is no tower on this plate. (`size` allows for the tower and its brim.)"""
        if plate not in self._plates():
            raise ValueError(f"No plate {plate}")
        if str(self.settings.get("enable_prime_tower")) != "1" or (
                len(self.filaments_used(plate)) < 2 and not self.has_painted_filaments()):
            return None
        xs, ys = self.settings.get("wipe_tower_x"), self.settings.get("wipe_tower_y")
        if not isinstance(xs, list) or not isinstance(ys, list) or not xs or not ys:
            return None
        while len(xs) < plate:
            xs.append(xs[-1])
        while len(ys) < plate:
            ys.append(ys[-1])
        x0, y0, x1, y1 = self.shared_area()
        ox, oy = self.plate_origin(plate)
        boxes = []
        for o in self.objects():
            if (o.plate or 1) == plate:
                lo, hi = self.bbox(o)
                boxes.append((lo[0] - ox - gap, lo[1] - oy - gap, hi[0] - ox + gap, hi[1] - oy + gap))

        def ok(x, y):
            return (x0 + 3 <= x and y0 + 3 <= y and x + size <= x1 and y + size <= y1 and
                    not any(x < b[2] and x + size > b[0] and y < b[3] and y + size > b[1] for b in boxes))

        cur = float(xs[plate - 1]), float(ys[plate - 1])
        if ok(*cur):
            return {"prime_tower_xy_mm": [round(v, 1) for v in cur], "moved": False}
        spots = [(x, y) for x in np.arange(x0 + 3, x1 - size + 0.01, 5) for y in np.arange(y0 + 3, y1 - size + 0.01, 5)]
        spots = [p for p in spots if ok(*p)]
        if not spots:
            return {"prime_tower_xy_mm": [round(v, 1) for v in cur], "moved": False,
                    "problem": f"No free {size:.0f} mm square that both nozzles can reach, so the prime tower doesn't "
                               "fit. Move or remove a part, or turn the tower off (enable_prime_tower=0) if you accept "
                               "less clean colour or material changes."}
        # the free spot nearest to where it was
        x, y = min(spots, key=lambda p: (p[0] - cur[0]) ** 2 + (p[1] - cur[1]) ** 2)
        xs[plate - 1], ys[plate - 1] = _fmt(float(x)), _fmt(float(y))
        return {"prime_tower_xy_mm": [round(float(x), 1), round(float(y), 1)], "moved": True}

    # ------------------------------------------------------------ objects
    def _resources(self) -> ET.Element:
        return self.model.find(C + "resources")

    def _build(self) -> ET.Element:
        return self.model.find(C + "build")

    def _items(self) -> list[ET.Element]:
        return self._build().findall(C + "item")

    def _item(self, obj_id: str) -> ET.Element:
        hits = [it for it in self._items() if it.get("objectid") == obj_id]
        if not hits:
            raise KeyError(f"No object with id {obj_id}")
        if len(hits) > 1:
            raise ValueError(f"Object {obj_id} has linked instances. Separate them in Studio before editing.")
        return hits[0]

    def ensure_unambiguous(self) -> None:
        ids = [it.get("objectid") for it in self._items()]
        if len(set(ids)) != len(ids):
            raise ValueError("This project has linked instances. Separate them in Studio before this operation.")

    def _ms_object(self, obj_id: str) -> ET.Element | None:
        for o in self.msettings.findall("object"):
            if o.get("id") == obj_id:
                return o
        return None

    def objects(self) -> list[ObjectInfo]:
        plates = self._plate_membership()
        wrappers = self._resources().findall(C + "object")
        res = {o.get("id"): o for o in wrappers}
        if len(res) != len(wrappers):
            raise ValueError("Duplicate object IDs in project")
        out = []
        seen = {}
        for it in self._items():
            oid = it.get("objectid")
            ro = res.get(oid)
            if ro is None:
                raise ValueError(f"Build item {oid} refers to a missing model")
            instance = str(seen.get(oid, 0))
            seen[oid] = int(instance) + 1
            pid, ident = plates.get((oid, instance), (None, None))
            comps = []
            for c in ro.iter(C + "component"):
                comps.append((c.get(P + "path") or MODEL, c.get("objectid"), parse_transform(c.get("transform"))))
            ms = self._ms_object(oid)
            name, settings, parts = f"object {oid}", {}, []
            if ms is not None:
                for md in ms.findall("metadata"):
                    k = md.get("key")
                    if k == "name":
                        name = md.get("value") or name
                    elif k:
                        settings[k] = md.get("value")
                for pt in ms.findall("part"):
                    meta = {m.get("key"): m.get("value") for m in pt.findall("metadata")}
                    part = {"id": pt.get("id"), "subtype": pt.get("subtype") or "normal_part",
                            "name": meta.get("name") or ""}
                    if meta.get("extruder"):
                        part["extruder"] = meta["extruder"]
                    parts.append(part)
            out.append(ObjectInfo(oid, name, parse_transform(it.get("transform")), comps, pid, settings, parts,
                                  instance, it.get("printable", "1").lower() not in ("0", "false"), ident))
        return out

    def find(self, ref: str) -> ObjectInfo:
        """Find an object by id, exact name, or unique case-insensitive name fragment."""
        objs = self.objects()
        hits = ([o for o in objs if o.id == str(ref)] or [o for o in objs if o.name == ref] or
                [o for o in objs if str(ref).lower() in o.name.lower()])
        if len(hits) == 1:
            self._item(hits[0].id)  # also reject linked instances
            return hits[0]
        if not hits:
            raise KeyError(f"No object matching {ref!r}. Objects: {[o.name for o in objs]}")
        if len({o.id for o in hits}) == 1:
            raise ValueError(f"Object {ref!r} has linked instances. Separate them in Studio before editing.")
        raise KeyError(f"{ref!r} matches several objects: {[o.name for o in hits]}; use the id")

    def _plate_membership(self) -> dict[tuple[str, str], tuple[int, str | None]]:
        out = {}
        for pid, pl in self._plates().items():
            for mi in pl.findall("model_instance"):
                values = {m.get("key"): m.get("value") for m in mi.findall("metadata")}
                if oid := values.get("object_id"):
                    item = oid, values.get("instance_id", "0")
                    if item in out:
                        raise ValueError(f"Ambiguous plate assignment for object {oid} instance {item[1]}")
                    out[item] = (pid, values.get("identify_id"))
        return out

    def plate_count(self) -> int:
        return max(1, len(self.msettings.findall("plate")))

    # ------------------------------------------------------------ geometry
    def meshes_of(self, obj: ObjectInfo, include_modifiers: bool = False) -> list[tuple[Mesh, np.ndarray, str]]:
        """Meshes of an object with their full world transform. Returns (mesh, 4x4, subtype)."""
        subtypes = {p["id"]: p["subtype"] for p in obj.parts}
        out = []
        for path, sub_id, ct in obj.components:
            key = path.lstrip("/")
            if key not in self._mesh_cache:
                self._mesh_cache[key] = _cached_meshes(self.files[key])
            mesh = self._mesh_cache[key].get(sub_id)
            if mesh is None:
                raise ValueError(f"Missing geometry for part {sub_id} of object {obj.id}")
            st = subtypes.get(sub_id, "normal_part")
            if st != "normal_part" and not include_modifiers:
                continue
            out.append((mesh, obj.item_transform @ ct, st))
        return out

    def world_parts(self, obj: ObjectInfo) -> Iterator[tuple[dict, np.ndarray]]:
        """Match each solid's metadata by component ID, independent of the order in model_settings.config."""
        parts = {p["id"]: p for p in obj.parts}
        meshes = self.meshes_of(obj, include_modifiers=True)
        for (_, pid, _), (mesh, m, subtype) in zip(obj.components, meshes, strict=True):
            if subtype != "normal_part":
                continue
            v = np.c_[mesh.vertices, np.ones(len(mesh.vertices))] @ m.T
            yield parts.get(pid, {"id": pid, "name": "", "subtype": subtype}), v[:, :3]

    def world_vertices(self, obj: ObjectInfo) -> np.ndarray:
        pts = [v for _, v in self.world_parts(obj)]
        return np.vstack(pts) if pts else np.zeros((0, 3))

    def bbox(self, obj: ObjectInfo) -> tuple[np.ndarray, np.ndarray]:
        v = self.world_vertices(obj)
        if len(v) == 0:
            raise ValueError(f"No supported model geometry for object {obj.id}. Import the model with new_project.")
        return v.min(0), v.max(0)

    def set_item_transform(self, obj_id: str, m: np.ndarray) -> None:
        self._item(obj_id).set("transform", format_transform(m))

    def apply_world(self, obj_id: str, m: np.ndarray, drop_to_bed: bool = True) -> None:
        """Left-multiply the object's placement by m (a world-space transform)."""
        obj = self.find(obj_id)
        new = m @ obj.item_transform
        self.set_item_transform(obj.id, new)
        if drop_to_bed:
            obj = self.find(obj.id)
            lo, _ = self.bbox(obj)
            if abs(lo[2]) > 1e-4:
                self.set_item_transform(obj.id, translate(dz=-lo[2]) @ new)

    # ------------------------------------------------------------ settings
    def get_setting(self, key: str):
        return self.settings.get(key)

    @staticmethod
    def is_protected_setting(key: str) -> bool:
        """Machine geometry, executable scripts and Studio-controlled metadata."""
        k = key.strip().lower()
        return ("gcode" in k or "post_process" in k or
                k.startswith(("machine_", "printer_", "extruder_", "print_extruder_", "filament_map",
                              "nozzle_diameter", "nozzle_volume", "physical_extruder_", "retract_lift_")) or
                k in {"different_settings_to_system", "print_settings_id", "inherits", "include",
                      "filament_settings_id", "filament_self_index", "filament_extruder_variant", "filament_ids",
                      "filament_type", "filament_colour", "filament_color", "filament_is_support",
                      "printable_area", "printable_height", "bed_exclude_area", "max_layer_height",
                      "min_layer_height", "nozzle_type", "nozzle_hrc", "compatible_printers",
                      "default_nozzle_volume_type", "bed_custom_texture", "bed_custom_model"})

    def set_setting(self, key: str, value, *, nozzle: int | None = None, filament: int | None = None) -> tuple:
        """Change one setting. On a two-nozzle printer many settings are lists with one entry per nozzle and
        hotend type (and, for filament settings, per filament): `nozzle` and `filament` (1-based) limit the
        change to those entries. A list value replaces the whole list and must have the same length."""
        if self.is_protected_setting(key):
            raise ValueError(f"{key} belongs to the machine, material or executable profile. Use validated presets.")
        if nozzle is not None and not 1 <= nozzle <= self.nozzle_count:
            raise ValueError(f"Invalid nozzle {nozzle}")
        if filament is not None and not 1 <= filament <= self.filament_count():
            raise ValueError(f"Invalid filament slot {filament}")
        if key not in self.settings:
            near = [k for k in self.settings if key.lower() in k.lower() or k.lower() in key.lower()][:8]
            raise KeyError(f"Unknown setting {key!r}" + (f"; did you mean one of {near}?" if near else ""))
        old = self.settings[key]
        if key == "flush_volumes_matrix" and not isinstance(value, list):
            raise ValueError("Use flush_multiplier to scale all purge amounts, or give the full flush_volumes_matrix list")
        if isinstance(value, list) and (nozzle is not None or filament is not None):
            raise ValueError("A scoped edit needs a single value. A full list replaces all slots.")
        if not isinstance(old, list) and (nozzle is not None or filament is not None):
            raise ValueError(f"{key} is shared by all nozzles and filaments")
        if key in ("support_filament", "support_interface_filament", "wall_filament", "sparse_infill_filament",
                   "solid_infill_filament") and (not str(value).isdigit() or int(value) > self.filament_count()):
            raise ValueError(f"{key} must be 0 or an existing filament slot")
        touched: set[int] | None = None  # filaments changed (None: not a per-filament setting)
        if isinstance(old, list):
            if isinstance(value, list):
                if len(value) != len(old):
                    raise ValueError(f"{key} has {len(old)} entries ({old}); give one value or exactly that many")
                new = [format_value(x) for x in value]
                if self._is_filament_key(key):
                    touched = set(range(1, self.filament_count() + 1))
            else:
                idx, touched = self._entries(key, len(old), nozzle, filament)
                new = [format_value(value) if i in idx else x for i, x in enumerate(old)]
        else:
            new = format_value(value)
        self.settings[key] = new
        self._mark_modified(key, touched)
        return old, new

    def _is_filament_key(self, key: str) -> bool:
        return key in FILAMENT_KEYS or (key.startswith("filament_") and not key.startswith("filament_map"))

    def filament_values(self, key: str, slot: int) -> list | None:
        """The entries of a filament setting that belong to one filament slot."""
        v = self.settings.get(key)
        if not isinstance(v, list):
            return None
        owner = [int(x) for x in self.settings.get("filament_self_index") or []]
        if len(v) != len(owner) or not owner:
            owner = list(range(1, self.filament_count() + 1))
        return [x for x, o in zip(v, owner) if o == slot] if len(v) == len(owner) else None

    def set_filament_values(self, key: str, slot: int, values: list) -> bool:
        """Put such entries back into another project; False if the setting has a different shape there."""
        if self.is_protected_setting(key) or not self._is_filament_key(key):
            return False
        cur = self.filament_values(key, slot)
        if cur is None or len(cur) != len(values):
            return False
        v = self.settings[key]
        owner = [int(x) for x in self.settings.get("filament_self_index") or []]
        if len(v) != len(owner):
            owner = list(range(1, self.filament_count() + 1))
        it = iter(values)
        self.settings[key] = [next(it) if o == slot else x for x, o in zip(v, owner)]
        self._mark_modified(key, {slot})
        return True

    def _entries(self, key: str, n: int, nozzle: int | None, filament: int | None) -> tuple[set[int], set[int] | None]:
        every = set(range(n))
        s = self.settings
        if not n:
            raise ValueError(f"{key} has no editable values")
        if self._is_filament_key(key):
            owner = [int(x) for x in s.get("filament_self_index") or []]
            if n == self.filament_count() and nozzle is None:
                owner = list(range(1, n + 1))
            elif n != len(owner) or set(owner) != set(range(1, self.filament_count() + 1)):
                raise ValueError(f"Cannot identify the filament and nozzle entries for {key}")
            idx = {i for i in every if filament is None or owner[i] == filament}
            if nozzle is not None:
                variants = s.get("filament_extruder_variant") or []
                if len(variants) != n or any(not v.startswith(("Bowden ", "Direct Drive ")) for v in variants):
                    raise ValueError(f"Cannot identify nozzle-specific variants for {key}")
                idx = {i for i in idx if variants[i].startswith("Bowden ") == (nozzle == AUX)}
            if not idx:
                raise ValueError(f"{key} has no entries for the requested filament and nozzle")
            return idx, {owner[i] for i in idx}
        if filament is not None:
            raise ValueError(f"{key} is not a per-filament setting")
        if nozzle is not None:
            owner = [int(x) for x in s.get("print_extruder_id") or []]
            if n != len(owner) or set(owner) != set(range(1, self.nozzle_count + 1)):
                raise ValueError(f"Cannot identify nozzle-specific entries for {key}")
            return {i for i in every if owner[i] == nozzle}, None
        return every, None

    def differs_by_nozzle(self, key: str, filament: int) -> bool:
        """True if a filament setting has other values for the auxiliary nozzle than for the main one."""
        v, owner = self.settings.get(key), [int(x) for x in self.settings.get("filament_self_index") or []]
        variants = self.settings.get("filament_extruder_variant") or []
        if not isinstance(v, list) or not self._is_filament_key(key) or not len(v) == len(owner) == len(variants):
            return False
        sides: dict[bool, set] = {True: set(), False: set()}
        for x, o, name in zip(v, owner, variants):
            if o == filament:
                sides[name.startswith("Bowden ")].add(x)
        return bool(sides[True] and sides[False]) and sides[True] != sides[False]

    def nozzle_specific(self, key: str) -> bool:
        """True if this print setting has separate values for the two nozzles."""
        v = self.settings.get(key)
        return (isinstance(v, list) and self.nozzle_count > 1 and not self._is_filament_key(key) and
                len(v) == len(self.settings.get("print_extruder_id") or []) and len(v) > 1)

    # Studio keeps these with the project, not in a preset, so they are never listed as preset changes.
    PROJECT_KEYS = frozenset({"curr_bed_type", "flush_multiplier", "flush_multiplier_fast", "flush_volumes_matrix",
                              "prime_volume_mode", "wipe_tower_x", "wipe_tower_y", "wipe_tower_rotation_angle",
                              "first_layer_print_sequence", "other_layers_print_sequence",
                              "other_layers_print_sequence_nums"})

    def _mark_modified(self, key: str, filaments: set[int] | None = None) -> None:
        if key in self.PROJECT_KEYS:
            return
        # Bambu Studio lists user-changed keys here: [print settings, filament 1, ..., filament n, printer].
        d = self.settings.get("different_settings_to_system")
        if not isinstance(d, list) or not d:
            return
        for i in sorted(filaments) if filaments else [0]:
            if i < len(d):
                keys = [k for k in d[i].split(";") if k]
                if key not in keys:
                    d[i] = ";".join([*keys, key])

    def set_object_setting(self, obj_id: str, key: str, value) -> None:
        self._item(obj_id)
        if self.is_protected_setting(key):
            raise ValueError(f"Cannot override {key} on an object")
        ms = self._ms_object(obj_id)
        if ms is None:
            raise KeyError(f"No settings block for object {obj_id}")
        for md in ms.findall("metadata"):
            if md.get("key") == key:
                md.set("value", str(value))
                return
        # insert after existing metadata, before parts
        el = ET.Element("metadata", {"key": key, "value": str(value)})
        idx = len(ms.findall("metadata"))
        ms.insert(idx, el)

    def clear_object_setting(self, obj_id: str, key: str) -> bool:
        self._item(obj_id)
        ms = self._ms_object(obj_id)
        for md in (ms.findall("metadata") if ms is not None else []):
            if md.get("key") == key:
                ms.remove(md)
                return True
        return False

    def rename(self, obj_id: str, name: str) -> None:
        self.set_object_setting(obj_id, "name", name)

    # ------------------------------------------------------------ add / remove
    def _next_ids(self) -> int:
        ids = [int(o.get("id")) for o in self.model.iter(C + "object")]
        for k, v in self.files.items():
            if k.startswith("3D/Objects/") and k.endswith(".model"):
                ids += [int(x) for x in (self._mesh_cache.get(k) or _cached_meshes(v))]
        return max(ids, default=0) + 1

    def _next_model_file(self) -> str:
        n = 1
        while f"3D/Objects/object_{n}.model" in self.files:
            n += 1
        return f"3D/Objects/object_{n}.model"

    def graft(self, other: "Project", obj_id: str, plate: int = 1) -> str:
        """Copy one object (with its meshes, settings and parts) from another project. Returns new id."""
        src = other.find(obj_id)
        res = {o.get("id"): o for o in other._resources().findall(C + "object")}
        src_res = res[src.id]
        id_map: dict[str, str] = {}
        nxt = self._next_ids()
        new_files: dict[str, str] = {}
        new_comps = []
        for c in src_res.iter(C + "component"):
            path = (c.get(P + "path") or "").lstrip("/")
            if path not in new_files:
                new_files[path] = self._next_model_file()
                self.files[new_files[path]] = b""  # reserve name
            sid = c.get("objectid")
            if not path or sid in id_map:
                raise ValueError("Separate linked meshes in Studio before adding this object")
            id_map[sid] = str(nxt)
            nxt += 1
            new_comps.append((path, sid, c.get("transform")))
        wrapper_id = str(nxt)
        # copy sub-model files with renumbered object ids
        for old_path, new_path in new_files.items():
            source = _editable_xml(other.files[old_path])
            resources = source.find(C + "resources")
            needed = {sid for path, sid, _ in new_comps if path == old_path}
            for node in resources.findall(C + "object"):
                sid = node.get("id")
                if sid not in needed:
                    resources.remove(node)
                    continue
                if node.find(C + "mesh") is None:
                    raise ValueError("Nested components cannot be added safely")
                node.set("id", id_map[sid])
                node.set(P + "UUID", str(uuid.uuid4()))
                needed.remove(sid)
            if needed:
                raise ValueError("Source model has missing component geometry")
            self.files[new_path] = _xml_bytes(source)
            self._add_rel(new_path)
        # wrapper resource
        ro = ET.SubElement(self._resources(), C + "object", {"id": wrapper_id, P + "UUID": str(uuid.uuid4()), "type": "model"})
        comps = ET.SubElement(ro, C + "components")
        for path, sid, tr in new_comps:
            ET.SubElement(comps, C + "component", {P + "path": "/" + new_files[path], "objectid": id_map[sid],
                                                   P + "UUID": str(uuid.uuid4()), "transform": tr or "1 0 0 0 1 0 0 0 1 0 0 0"})
        it = other._item(src.id)
        ET.SubElement(self._build(), C + "item", {"objectid": wrapper_id, P + "UUID": str(uuid.uuid4()),
                                                  "transform": format_transform(src.item_transform), "printable": it.get("printable", "1")})
        # model_settings object block
        sms = other._ms_object(src.id)
        if sms is not None:
            new = ET.fromstring(ET.tostring(sms))
            new.set("id", wrapper_id)
            for pt in new.findall("part"):
                pt.set("id", id_map.get(pt.get("id"), pt.get("id")))
                if pt.get("uuid"):
                    pt.set("uuid", str(uuid.uuid4()))
            plate_el = self.msettings.find("plate")
            idx = list(self.msettings).index(plate_el) if plate_el is not None else len(self.msettings)
            self.msettings.insert(idx, new)
        self._add_to_plate(wrapper_id, plate)
        self._mesh_cache.clear()
        return wrapper_id

    def _add_rel(self, path: str) -> None:
        root = ET.fromstring(self.files[RELS]) if RELS in self.files else ET.Element("{%s}Relationships" % NS_REL)
        rels = root.findall("{%s}Relationship" % NS_REL)
        ids = [int(r.get("Id", "rel-0").split("-")[-1]) for r in rels if r.get("Id", "").startswith("rel-")]
        ET.SubElement(root, "{%s}Relationship" % NS_REL, {
            "Target": "/" + path, "Id": f"rel-{max(ids, default=0) + 1}",
            "Type": "http://schemas.microsoft.com/3dmanufacturing/2013/01/3dmodel"})
        self.files[RELS] = _rel_bytes(root)

    def _add_to_plate(self, obj_id: str, plate: int) -> None:
        plates = self._plates()
        target = plates.get(plate)
        if target is None:
            if plates or plate != 1:
                raise ValueError(f"No plate {plate}")
            target = ET.SubElement(self.msettings, "plate")
            ET.SubElement(target, "metadata", key="plater_id", value="1")
        used = {int(m.get("value")) for m in self.msettings.iter("metadata") if m.get("key") == "identify_id"}
        ident = max(used, default=100) + 7
        mi = ET.SubElement(target, "model_instance")
        for k, v in (("object_id", obj_id), ("instance_id", "0"), ("identify_id", str(ident))):
            ET.SubElement(mi, "metadata", {"key": k, "value": v})

    def remove(self, obj_id: str) -> None:
        obj = self.find(obj_id)
        if any(c.get("objectid") == obj.id and not c.get(P + "path") for c in self.model.iter(C + "component")):
            raise ValueError("Cannot delete a resource referenced by another component")
        self._build().remove(self._item(obj.id))
        for ro in self._resources().findall(C + "object"):
            if ro.get("id") == obj.id:
                self._resources().remove(ro)
        ms = self._ms_object(obj.id)
        if ms is not None:
            self.msettings.remove(ms)
        for pl in self.msettings.findall("plate"):
            for mi in pl.findall("model_instance"):
                if any(m.get("key") == "object_id" and m.get("value") == obj.id for m in mi.findall("metadata")):
                    pl.remove(mi)
        # sub-model files are left in place if shared; drop the ones only this object used
        still = {(c.get(P + "path") or "").lstrip("/") for c in self.model.iter(C + "component")}
        for path, _, _ in obj.components:
            k = path.lstrip("/")
            if k != MODEL and k not in still and k in self.files:
                del self.files[k]
                self._drop_rel(k)
        self._mesh_cache.clear()

    def _drop_rel(self, path: str) -> None:
        if RELS not in self.files:
            return
        root = ET.fromstring(self.files[RELS])
        for r in root.findall("{%s}Relationship" % NS_REL):
            if r.get("Target", "").lstrip("/") == path:
                root.remove(r)
        self.files[RELS] = _rel_bytes(root)

    # ------------------------------------------------------------ modifiers
    def add_part_mesh(self, obj_id: str, mesh: Mesh, world: np.ndarray, subtype: str, name: str) -> str:
        """Add a mesh part (e.g. support_enforcer / support_blocker / modifier_part) to an object.

        `world` places the mesh in bed coordinates; it is converted into the object's frame.
        """
        obj = self.find(obj_id)
        path = obj.components[0][0].lstrip("/")
        local = np.linalg.inv(obj.item_transform) @ world
        new_id = str(self._next_ids())
        if path == MODEL or self._ms_object(obj.id) is None:
            raise ValueError("This model needs to be converted in Studio before adding modifiers")
        root = _editable_xml(self.files[path])
        resources = root.find(C + "resources")
        part = ET.SubElement(resources, C + "object", {"id": new_id, P + "UUID": str(uuid.uuid4()), "type": "model"})
        body = ET.SubElement(part, C + "mesh")
        verts = ET.SubElement(body, C + "vertices")
        tris = ET.SubElement(body, C + "triangles")
        for x, y, z in mesh.vertices:
            ET.SubElement(verts, C + "vertex", x=_fmt(x), y=_fmt(y), z=_fmt(z))
        for a, b, c in mesh.triangles:
            ET.SubElement(tris, C + "triangle", v1=str(a), v2=str(b), v3=str(c))
        self.files[path] = _xml_bytes(root)
        for ro in self._resources().findall(C + "object"):
            if ro.get("id") == obj.id:
                ET.SubElement(ro.find(C + "components"), C + "component", {
                    P + "path": "/" + path, "objectid": new_id, P + "UUID": str(uuid.uuid4()),
                    "transform": format_transform(local)})
        ms = self._ms_object(obj.id)
        part = ET.SubElement(ms, "part", {"id": new_id, "subtype": subtype, "uuid": str(uuid.uuid4())})
        ET.SubElement(part, "metadata", {"key": "name", "value": name})
        ET.SubElement(part, "metadata", {"key": "matrix", "value": _matrix16(local)})
        self._mesh_cache.clear()
        return new_id

    def remove_part(self, obj_id: str, part_id: str) -> None:
        obj = self.find(obj_id)
        ms = self._ms_object(obj.id)
        found = [pt for pt in ms.findall("part") if pt.get("id") == part_id] if ms is not None else []
        if len(found) != 1 or found[0].get("subtype") not in ("support_enforcer", "support_blocker", "modifier_part"):
            raise ValueError("Expected the ID of exactly one support or settings modifier")
        ms.remove(found[0])
        for ro in self._resources().findall(C + "object"):
            if ro.get("id") == obj.id:
                comps = ro.find(C + "components")
                for c in comps.findall(C + "component"):
                    if c.get("objectid") == part_id:
                        comps.remove(c)
        self._mesh_cache.clear()

    # ------------------------------------------------------------ painting
    def paint_supports(self, obj_id: str, select_fn, mode: str) -> int:
        """Paint whole triangles of an object's model parts as support enforcer/blocker.

        select_fn(world_tri_vertices (m,3,3), world_normals (m,3)) -> bool mask.
        mode: 'enforce', 'block' or 'clear' (clear removes painting on selected triangles).
        Encoding matches Bambu's TriangleSelector: unsplit triangle state<<2 -> "4" enforcer, "8" blocker.
        """
        if mode not in ("enforce", "block", "clear"):
            raise ValueError("Choose enforce, block or clear")
        code = {"enforce": "4", "block": "8", "clear": None}[mode]
        obj = self.find(obj_id)
        # Distinct wrappers can also share a mesh. Painting it would change all copies.
        refs = [(p.lstrip("/"), sid) for o in self.objects() for p, sid, _ in o.components]
        subtypes = {p["id"]: p["subtype"] for p in obj.parts}
        edits = {}
        total = 0
        for path, sub_id, ct in obj.components:
            key = path.lstrip("/")
            if subtypes.get(sub_id, "normal_part") != "normal_part":
                continue
            if key == MODEL or refs.count((key, sub_id)) != 1:
                raise ValueError("Separate linked or inline geometry in Studio before painting")
            if key not in edits:
                edits[key] = (parse_meshes(self.files[key]), {})
            meshes, masks = edits[key]
            mesh = meshes[sub_id]
            m = obj.item_transform @ ct
            wv = (np.c_[mesh.vertices, np.ones(len(mesh.vertices))] @ m.T)[:, :3]
            tri = wv[mesh.triangles]
            n = np.cross(tri[:, 1] - tri[:, 0], tri[:, 2] - tri[:, 0])
            if np.linalg.det(m[:3, :3]) < 0:
                n *= -1
            n /= np.linalg.norm(n, axis=1, keepdims=True) + 1e-12
            mask = np.asarray(select_fn(tri, n), dtype=bool)
            if mask.shape != (len(tri),):
                raise ValueError("Support selection did not match the triangle count")
            if mask.any():
                masks[sub_id] = mask
                total += int(mask.sum())
        # Commit only after every member passes a topology check.
        updated = {k: _rewrite_triangles(self.files[k], before, masks, code)
                   for k, (before, masks) in edits.items() if masks}
        self.files.update(updated)
        self._mesh_cache.clear()
        return total

    def painted_counts(self, obj: ObjectInfo) -> dict[str, int]:
        out = {"enforced": 0, "blocked": 0, "partial": 0}
        for mesh, _, _ in self.meshes_of(obj):
            for k, count in mesh.paint_counts.items():
                out[k] += count
        return out


def _editable_xml(data: bytes) -> ET.Element:
    if len(data) > 128 * 1024 * 1024:
        raise ValueError("This mesh is too large for in-memory editing. Simplify it in Studio first.")
    return ET.fromstring(data)


def _rewrite_triangles(data: bytes, before: dict[str, Mesh], masks: dict[str, np.ndarray], code: str | None) -> bytes:
    root = _editable_xml(data)
    found = set()
    for node in root.iter(C + "object"):
        sid = node.get("id")
        if sid not in masks:
            continue
        found.add(sid)
        faces = node.findall(f"{C}mesh/{C}triangles/{C}triangle")
        for face, selected in zip(faces, masks[sid], strict=True):
            if selected:
                if code is None:
                    face.attrib.pop("paint_supports", None)
                else:
                    face.set("paint_supports", code)
    out = _xml_bytes(root)
    del root
    after = parse_meshes(out)
    if found != masks.keys() or before.keys() != after.keys() or any(
        not np.array_equal(m.vertices, after[sid].vertices) or not np.array_equal(m.triangles, after[sid].triangles)
        for sid, m in before.items()
    ):
        raise ValueError("Painting would change the mesh. No changes made.")
    return out


def _matrix16(m: np.ndarray) -> str:
    return " ".join(_fmt(x) for x in m.reshape(-1))


def _rel_bytes(root: ET.Element) -> bytes:
    # Avoid changing the process-wide default namespace during concurrent saves.
    for element in root.iter():
        element.tag = element.tag.removeprefix("{" + NS_REL + "}")
    root.set("xmlns", NS_REL)
    return _xml_bytes(root)


def _xml_bytes(root: ET.Element) -> bytes:
    buf = io.BytesIO()
    ET.ElementTree(root).write(buf, encoding="UTF-8", xml_declaration=True)
    return buf.getvalue()


def box_mesh(size: tuple[float, float, float]) -> Mesh:
    if len(size) != 3 or any(not math.isfinite(s) or s <= 0 for s in size):
        raise ValueError("Box dimensions must be three positive lengths")
    sx, sy, sz = (s / 2 for s in size)
    v = np.array([[-sx, -sy, -sz], [sx, -sy, -sz], [sx, sy, -sz], [-sx, sy, -sz],
                  [-sx, -sy, sz], [sx, -sy, sz], [sx, sy, sz], [-sx, sy, sz]])
    t = np.array([[0, 2, 1], [0, 3, 2], [4, 5, 6], [4, 6, 7], [0, 1, 5], [0, 5, 4],
                  [1, 2, 6], [1, 6, 5], [2, 3, 7], [2, 7, 6], [3, 0, 4], [3, 4, 7]])
    return Mesh(v, t)


def cylinder_mesh(radius: float, height: float, segments: int = 32) -> Mesh:
    if not 3 <= segments <= 4096 or any(not math.isfinite(s) or s <= 0 for s in (radius, height)):
        raise ValueError("The cylinder needs a positive radius and height and 3–4096 segments")
    ang = np.linspace(0, 2 * np.pi, segments, endpoint=False)
    ring = np.c_[radius * np.cos(ang), radius * np.sin(ang)]
    v = np.vstack([np.c_[ring, np.full(segments, -height / 2)], np.c_[ring, np.full(segments, height / 2)],
                   [[0, 0, -height / 2], [0, 0, height / 2]]])
    b, t_ = 2 * segments, 2 * segments + 1
    tris = []
    for i in range(segments):
        j = (i + 1) % segments
        tris += [[i, j, segments + j], [i, segments + j, segments + i], [b, j, i], [t_, segments + i, segments + j]]
    return Mesh(v, np.array(tris))
