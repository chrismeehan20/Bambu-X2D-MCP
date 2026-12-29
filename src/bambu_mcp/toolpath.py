"""Read Studio toolpaths without loading a whole print into memory."""
from __future__ import annotations

import hashlib
import math
import os
import re
import stat
import zipfile
from bisect import bisect_left
from collections import Counter
from contextlib import contextmanager
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

MAX_ARCHIVE = 2 * 1024**3
MAX_UNPACKED = 4 * 1024**3
MAX_BYTES = 2 * 1024**3  # one unpacked plate
MAX_LINE = 1024 * 1024
MAX_LAYERS = 100_000
MAX_EVENTS = 4096
MAX_CUSTOM_BYTES = 1024 * 1024
_EXTRUDE = re.compile(rb"E([+-]?(?:\d+\.?\d*|\.\d+))")
_TEMP = re.compile(rb"^M0*(104|109|140|190|141|191)(?![.\d])")
_VALUE = re.compile(rb"[SR]\s*\+?(\d+\.?\d*|\.\d+)")
_PAUSE = re.compile(rb"^M0*400(?![.\d])[^;]*?U\s*0*1(?:\.0*)?(?![.\d])")
_KIND = {b"104": "nozzle", b"109": "nozzle", b"140": "bed", b"190": "bed", b"141": "chamber", b"191": "chamber"}


class ToolpathError(ValueError):
    """The toolpath is damaged, or too large to be a print."""


@dataclass
class Toolpath:
    md5: str = ""
    layers: list[float] = field(default_factory=list)  # height of each layer, in printing order
    layers_expected: int | None = None
    printed_mm: float = 0.0  # filament pushed while moving over the plate
    finished: bool = False
    support_layers: int = 0
    support_extrusion_mm: float = 0.0
    max_temp: dict[str, float] = field(default_factory=dict)
    pauses: list[float] = field(default_factory=list)
    custom: list[tuple[float, list[str]]] = field(default_factory=list)
    extrusions: list[int] = field(default_factory=list)  # per-layer drawing budget
    tool_changes: list[tuple[float, int]] = field(default_factory=list)
    after_end: bool = False

    @property
    def prints(self) -> bool:
        return self.printed_mm > 0

    def problems(self) -> list[str]:
        """Why this can't be a whole print. Empty if nothing says so."""
        out = []
        if not self.prints:
            out.append("The toolpath never prints anything")
        if self.layers_expected is None:
            out.append("The toolpath doesn't say how many layers it should have")
        elif not self.layers or len(self.layers) != self.layers_expected:
            out.append(f"The toolpath is incomplete: {len(self.layers)} of {self.layers_expected} layers")
        elif self.extrusions and not self.extrusions[-1]:
            out.append("The toolpath is incomplete: no extrusion on the last layer")
        if not self.finished:
            out.append("The toolpath has no end")
        if self.after_end:
            out.append("The toolpath continues after its end marker")
        return out

    def facts(self) -> dict:
        heights = sorted(set(self.layers))
        return {"complete": not self.problems(), "layers": len(self.layers), "top_mm": max(self.layers, default=0.0),
                **{f"{k}_max_c": self.max_temp.get(k) for k in ("nozzle", "bed", "chamber")},
                "pauses_when_mm_tall": [_reached(heights, z) for z in sorted(set(self.pauses))],
                "custom_gcode_at_mm": sorted({z for z, lines in self.custom if lines})}


def check_size(path: Path) -> None:
    info = path.stat()
    if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_ARCHIVE:
        raise ToolpathError("Expected a sliced 3MF file of at most 2 GiB")


def scan(sliced: Path, plate: int) -> Toolpath:
    """Read one plate, or reuse the reading of exactly these bytes. KeyError if this plate has no toolpath."""
    with scanner(sliced) as (_, read):
        return read(plate)


class _Source:
    """Open archive, excluded from the cache key because the digest already identifies it."""

    def __init__(self, archive: zipfile.ZipFile, before: os.stat_result):
        self.archive = archive
        self.before = before

    def verify(self, after: os.stat_result) -> None:
        before = self.before
        if (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns) != (
                after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns):
            raise ToolpathError("The sliced file changed while it was being read. Try again.")

    def __eq__(self, other):
        return isinstance(other, _Source)

    def __hash__(self):
        return 0


@contextmanager
def scanner(sliced: Path):
    """Hash and inspect the same open file, once for all plates in a summary."""
    check_size(sliced)
    with sliced.open("rb") as stream:
        before = os.fstat(stream.fileno())
        content = hashlib.file_digest(stream, "sha256").hexdigest()
        with zipfile.ZipFile(stream) as archive:
            members = archive.infolist()
            if len(members) > 4096 or sum(m.file_size for m in members) > MAX_UNPACKED:
                raise ToolpathError("Sliced 3MF exceeds 4096 files or 4 GiB unpacked")
            if len({m.filename.casefold() for m in members}) != len(members):
                raise ToolpathError("Ambiguous duplicate members in sliced archive")
            source = _Source(archive, before)
            try:
                yield archive, lambda plate: _scan(content, plate, source)
            finally:
                source.archive = None  # cached results need no directory entries or open handles
        source.verify(sliced.stat())


def lines(archive: zipfile.ZipFile, plate: int):
    """Stream bounded G-code lines for both inspection and the preview."""
    info = archive.getinfo(f"Metadata/plate_{plate}.gcode")
    if info.file_size > MAX_BYTES:
        raise ToolpathError(f"Plate {plate}: the toolpath is larger than {MAX_BYTES // 1024**3} GB unpacked")
    with archive.open(info) as stream:
        while line := stream.readline(MAX_LINE + 1):
            if len(line) > MAX_LINE or b"\0" in line or (b"\r" in line and b"\r" in line.removesuffix(b"\r\n")):
                raise ToolpathError(f"Plate {plate}: the toolpath isn't readable G-code")
            yield line


@lru_cache(maxsize=8)
def _scan(content: str, plate: int, source: _Source) -> Toolpath:
    out = Toolpath()
    digest = hashlib.md5(usedforsecurity=False)
    z = last_e = 0.0
    absolute_e = support = False
    last_support = -1
    collecting: list[str] | None = None
    custom_bytes = custom_lines = 0
    for line in lines(source.archive, plate):
        digest.update(line)
        if out.finished and line.strip() and not line.lstrip().startswith(b";"):
            out.after_end = True
        if collecting is not None:
            if line.startswith(b";") or not line.strip():
                if line.startswith(b";") or collecting:
                    out.custom.append((z, collecting))
                    collecting = None
            else:
                custom_bytes += len(line)
                custom_lines += 1
                if custom_bytes > MAX_CUSTOM_BYTES or custom_lines > MAX_EVENTS:
                    raise ToolpathError(f"Plate {plate}: too much custom G-code to inspect")
                collecting.append(line.decode("utf-8", "replace").strip())
        if line.startswith(b";"):
            if line.startswith(b"; Z_HEIGHT:"):
                z = round(float(line[11:]), 4)
                if not math.isfinite(z) or not 0 < z <= 10000 or len(out.layers) >= MAX_LAYERS:
                    raise ToolpathError(f"Plate {plate}: invalid height or too many layers")
                out.after_end |= out.finished
                out.layers.append(z)
                out.extrusions.append(0)
                support = False
            elif line.startswith(b"; FEATURE:"):
                support = line.startswith(b"; FEATURE: Support")
            elif line.startswith(b"; CUSTOM_GCODE"):
                if len(out.custom) >= MAX_EVENTS:
                    raise ToolpathError(f"Plate {plate}: too many custom events")
                collecting = []
            elif line.strip() == b"; EXECUTABLE_BLOCK_END":
                out.after_end |= out.finished
                out.finished = True
            elif line.startswith(b"; total layer number:"):
                if out.layers_expected is not None or out.layers:
                    raise ToolpathError(f"Plate {plate}: ambiguous layer count")
                out.layers_expected = int(line.split(b":", 1)[1])
            continue
        text = line.lstrip()
        if text[:1] in (b"M", b"m", b"N", b"n"):
            command = text.partition(b";")[0].upper()
            if command.startswith(b"N"):
                command = re.sub(rb"^N\d+\s*", b"", command)
            if _PAUSE.match(command):
                if len(out.pauses) >= MAX_EVENTS:
                    raise ToolpathError(f"Plate {plate}: too many pauses")
                out.pauses.append(z)
            elif m := _TEMP.match(command):
                kind = _KIND[m[1]]
                for v in _VALUE.finditer(command, m.end()):
                    value = float(v[1])
                    if not math.isfinite(value):
                        raise ToolpathError(f"Plate {plate}: invalid temperature")
                    if value > 0:
                        out.max_temp[kind] = max(out.max_temp.get(kind, 0.0), value)
            elif re.match(rb"^M8[23](?:\s|$)", command):
                absolute_e = command[2:3] == b"2"
        elif text.startswith(b"T") and (change := re.match(rb"T(\d{1,2})\b", text)):
            if len(out.tool_changes) >= MAX_LAYERS:
                raise ToolpathError(f"Plate {plate}: too many tool changes")
            out.tool_changes.append((z, int(change[1]) + 1))
        elif text.startswith(b"G") and b"E" in text:
            move = text.partition(b";")[0]
            if not (e := _EXTRUDE.search(move)):
                continue
            value = float(e[1])
            if not math.isfinite(value):
                raise ToolpathError(f"Plate {plate}: invalid extrusion")
            if move.startswith(b"G92 "):
                last_e = value
            elif move[1:3] in (b"0 ", b"1 ", b"2 ", b"3 "):
                pushed = value - last_e if absolute_e else value
                last_e += pushed
                if pushed > 0 and out.layers and not out.finished and (b"X" in move or b"Y" in move):
                    out.printed_mm += pushed
                    out.extrusions[-1] += 1
                    if support:
                        out.support_extrusion_mm += pushed
                        if last_support != len(out.layers):
                            last_support = len(out.layers)
                            out.support_layers += 1
    if collecting:
        out.custom.append((z, collecting))
    if not math.isfinite(out.printed_mm):
        raise ToolpathError(f"Plate {plate}: invalid total extrusion")
    # Do not cache a scan under the old digest if the underlying file changed in place.
    source.verify(os.fstat(source.archive.fp.fileno()))
    out.md5 = digest.hexdigest()
    return out


def acting_layer(layers: list[float], height: float) -> float | None:
    """The layer Studio acts on for an event: the nearest one, the upper of two equally near ones, and none above the
    top. The event comes *before* that layer is printed. (ToolOrdering::assign_custom_gcodes)"""
    if not layers or height > layers[-1] + 0.005:
        return None
    i = bisect_left(layers, height + 1e-6)
    near = layers[max(0, i - 1):i + 1]
    return min(near, key=lambda z: (round(abs(z - height), 4), -z))


def _reached(layers: list[float], before: float) -> float:
    """How tall the print is when something happens before the layer that ends at `before`."""
    i = bisect_left(layers, before - 0.0005)
    return layers[i - 1] if i else 0.0


def compare_events(events: list[dict], path: Toolpath) -> dict[str, list[str]]:
    """Match each request to at most one actual command block at its acting layer."""
    out: dict[str, list[str]] = {"found": [], "missing": [], "ignored": [], "unexpected": [], "pauses_when_tall": []}
    layers = sorted(set(path.layers))
    pauses = Counter(path.pauses)
    custom = Counter((z, tuple(lines)) for z, lines in path.custom if lines)
    changes = Counter(path.tool_changes)
    # A pause inside a custom block is part of that request, not a second standalone pause.
    for z, lines in path.custom:
        pauses[z] = max(0, pauses[z] - sum(bool(_PAUSE.match(line.upper().encode())) for line in lines))
    for e in events:
        height, name = e["height_mm"], f"{e['event']} at {e['height_mm']:g} mm"
        z = acting_layer(layers, height)
        if e["event"] == "pause":
            found = pauses[z] > 0
            if found:
                pauses[z] -= 1
                out["pauses_when_tall"].append(f"{_reached(layers, z):g}")
        elif e.get("commands"):
            key = z, tuple(c["command"] for c in e["commands"])
            found = custom[key] > 0
            if found:
                custom[key] -= 1
                if any(_PAUSE.match(line.upper().encode()) for line in key[1]):
                    out["pauses_when_tall"].append(f"{_reached(layers, z):g}")
        elif e["event"] == "colour change":
            out["ignored"].append(name)
            continue
        elif e["event"] == "filament change":
            key = z, e.get("to_filament")
            found = changes[key] > 0
            if found:
                changes[key] -= 1
        else:
            continue
        out["found" if found else "missing"].append(name)
    out["unexpected"] += [f"pause at {z:g} mm" for z in sorted(pauses.elements())]
    out["unexpected"] += [f"custom G-code at {z:g} mm" for z, _ in custom.elements()]
    return out
