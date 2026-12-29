"""Transactional workspace operations shared by all stdio clients on this Mac."""
from __future__ import annotations

import fcntl
import hashlib
import json
import math
import os
import re
import shutil
import tempfile
import unicodedata
import uuid
from collections import Counter
from contextlib import contextmanager
from pathlib import Path

from . import toolpath
from .threemf import Project


def digest(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def slice_digest(path: Path) -> str:
    toolpath.check_size(path)
    return digest(path)


def private_dir(path: Path) -> Path:
    if path.is_symlink():
        raise ValueError(f"Workspace directories must not be symbolic links: {path}")
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    return path


@contextmanager
def project_lock(workspace: Path, name: str):
    """Lock the full read/modify/commit operation, including the initial existence check."""
    key = unicodedata.normalize("NFC", name).casefold()
    key = hashlib.sha256(key.encode()).hexdigest()
    locks = private_dir(private_dir(workspace) / ".locks")
    fd = os.open(locks / key, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


@contextmanager
def stage_new(destination: Path):
    if destination.exists() or destination.is_symlink():
        raise FileExistsError(f"Project folder {destination.name!r} already exists. Choose another name.")
    stage_root = private_dir(destination.parent / ".staging")
    with tempfile.TemporaryDirectory(dir=stage_root) as tmp:
        staged = Path(tmp)
        yield staged
        # The project lock guards concurrent creates. Never recursively remove the destination.
        if destination.exists() or destination.is_symlink():
            raise FileExistsError(f"Project folder {destination.name!r} appeared during creation")
        staged.rename(destination)


def atomic_copy(source: Path, target: Path, *, overwrite: bool = False):
    """Install a complete private copy without following a destination symlink."""
    with tempfile.TemporaryDirectory(dir=target.parent) as tmp:
        staged = Path(tmp) / "copy"
        with source.open("rb") as src, staged.open("xb") as dst:
            os.fchmod(dst.fileno(), 0o600)
            shutil.copyfileobj(src, dst)
        if overwrite:
            if target.is_symlink():
                raise ValueError("Cannot overwrite a symbolic link")
            staged.replace(target)
        else:
            try:
                os.link(staged, target)
            except FileExistsError:
                raise FileExistsError(f"{target} already exists. Choose another name or explicitly overwrite it.") from None


def invalidate(folder: Path):
    (folder / "current-slice.json").unlink(missing_ok=True)


def validate_plates(project: Project, summary: dict, selected: int):
    """Compare printable instances on the requested plate(s) against the actual CLI output."""
    names: dict[int, Counter] = {}
    instances: dict[int, Counter] = {}
    for obj in project.objects():
        if obj.printable and obj.plate and selected in (0, obj.plate):
            names.setdefault(obj.plate, Counter())[obj.name] += 1
            instances.setdefault(obj.plate, Counter())[(obj.name, obj.identify_id)] += 1
    found = set()
    for row in summary.get("plates", []):
        plate = row["plate"]
        if not row.get("has_toolpath") and not row["objects"] and plate not in names:
            continue  # Studio can include empty plates in a multi-plate archive.
        if plate not in names or plate in found:
            raise ValueError(f"Unexpected or duplicate sliced plate {plate}")
        found.add(plate)
        if not row.get("has_toolpath") or not row.get("filaments"):
            raise ValueError(f"Plate {plate} has no usable sliced toolpath or materials")
        if row.get("toolpath_problems"):
            raise ValueError(f"Plate {plate}: {'; '.join(row['toolpath_problems'])}. Slice it again.")
        if row.get("objects_outside_bed") or row.get("skipped_objects") or Counter(row["objects"]) != names[plate]:
            raise ValueError(f"Plate {plate}: printed objects differ from the project, were skipped or are outside the bed")
        ids = row.get("object_ids") or []
        if all(ident for _, ident in instances[plate]) and (
                any(ids) or any(count > 1 for count in names[plate].values())):
            if len(ids) != len(row["objects"]) or Counter(zip(row["objects"], ids)) != instances[plate]:
                raise ValueError(f"Plate {plate}: sliced instance IDs differ from the printable project")
        if row.get("fatal_warnings"):
            raise ValueError(f"Plate {plate}: {row['fatal_warnings']}")
        if row.get("printer_model") and row["printer_model"] not in {"X2D", "Bambu Lab X2D", "N6", "20P"}:
            raise ValueError(f"Unexpected sliced printer model {row['printer_model']}")
        mapping = project.filament_nozzles(plate)
        for fil in row["filaments"]:
            slot = fil["slot"]
            if not 1 <= slot <= len(mapping) or fil["nozzle"] not in ("main", "auxiliary"):
                raise ValueError(f"Plate {plate}: unrecognized filament or nozzle mapping")
            side = 0 if fil["nozzle"] == "main" else 1
            if not project.auto_nozzles(plate) and mapping[slot - 1] != side + 1:
                raise ValueError(f"Plate {plate}: the slicer changed the assigned nozzle for filament {slot}")
            settings = project.settings
            diameter = float(fil.get("nozzle_mm") or 0)
            if not math.isclose(diameter, float(settings["nozzle_diameter"][side]), abs_tol=0.001):
                raise ValueError(f"Plate {plate}: wrong or missing nozzle diameter for filament {slot}")
            if settings.get("nozzle_volume_type") and fil.get("nozzle_flow") != settings["nozzle_volume_type"][side]:
                raise ValueError(f"Plate {plate}: wrong or missing hotend type for filament {slot}")
            for key, field in (("filament_ids", "filament_id"), ("filament_type", "type"),
                               ("filament_colour", "color")):
                if not settings.get(key):
                    continue
                expected = settings[key][slot - 1]
                actual = fil.get(field) or ""
                if field == "color":
                    expected, actual = expected[:7].upper(), actual[:7].upper()
                if expected and expected != actual:
                    raise ValueError(f"Plate {plate}: wrong or missing {field} for filament {slot}")
    if not names or set(names) != found:
        raise ValueError(f"Missing printable plates in slice. Expected {sorted(names)}, got {sorted(found)}")
    return sorted(found)


def publish_slice(folder: Path, source_hash: str, staged: Path, plates: list[int]) -> Path:
    """One atomic manifest is the sole pointer to the current, immutable artifact."""
    dest = private_dir(folder / "sliced")
    revision = uuid.uuid4().hex[:16]
    result = dest / f"{revision}-{folder.name[:48]}.gcode.3mf"
    record = {"source": source_hash, "sha256": slice_digest(staged), "file": result.name, "plates": plates}
    with tempfile.TemporaryDirectory(dir=folder) as tmp:
        pending = Path(tmp) / "current-slice.json"
        pending.write_text(json.dumps(record), encoding="utf-8")
        # A failed ledger update must leave the old manifest intact. Commit that pointer last.
        ledger = private_dir(folder.parent / LEDGER)
        note = Path(tmp) / "made-here.json"
        note.write_text(json.dumps({"project": folder.name}), encoding="utf-8")
        if digest(folder / "project.3mf") != source_hash:
            raise RuntimeError("The project changed during slicing. Slice it again.")
        note.replace(ledger / f"{record['sha256']}.json")
        staged.replace(result)
        pending.replace(folder / "current-slice.json")
    return result


# Every slice made here, by content, so that a copy is recognised wherever it is and whatever it's called.
LEDGER = ".slices"


def made_here(workspace: Path, path: Path, sha256: str) -> str | None:
    """The project a sliced file came from, or None for a file from elsewhere."""
    # Preserve the actual owner in the workspace, including for older files and two identical projects.
    try:
        parts = path.resolve().relative_to(workspace.resolve()).parts
    except ValueError:
        parts = ()
    if len(parts) == 3 and parts[1] in ("sliced", "review") and not parts[0].startswith("."):
        return parts[0]
    ledger = workspace / LEDGER
    note = ledger / f"{sha256}.json"
    if ledger.is_symlink() or note.is_symlink():
        raise ValueError("Cannot verify the slice origin through a symbolic link")
    try:
        name = json.loads(note.read_text(encoding="utf-8"))["project"]
        if isinstance(name, str) and name and "/" not in name and not name.startswith("."):
            return name
    except FileNotFoundError:
        return None
    except (OSError, ValueError, KeyError, TypeError):
        pass
    raise ValueError("Cannot verify the slice origin. Slice the project again first.")


def is_current(folder: Path, sha256: str) -> bool:
    """Whether this exact slice is the one that belongs to the project as it is now."""
    try:
        return _current_slice(folder)[1] == sha256
    except ValueError:
        return False


def current_slice(folder: Path, plate: int | None = None) -> Path:
    return _current_slice(folder, plate)[0]


def _current_slice(folder: Path, plate: int | None = None) -> tuple[Path, str]:
    try:
        manifest = folder / "current-slice.json"
        if (folder.is_symlink() or manifest.is_symlink() or (folder / "sliced").is_symlink()
                or (folder / "project.3mf").is_symlink() or not manifest.is_file() or manifest.stat().st_size > 65536):
            raise ValueError
        info = json.loads(manifest.read_text(encoding="utf-8"))
        name = info["file"]
        if not re.fullmatch(r"[a-f0-9]{16}-[^/]+\.gcode\.3mf", name):
            raise ValueError
        out = folder / "sliced" / name
        plates = info["plates"]
        if (out.is_symlink() or not out.is_file() or digest(folder / "project.3mf") != info["source"]
                or slice_digest(out) != info["sha256"] or not isinstance(plates, list) or not plates
                or any(type(p) is not int or p < 1 for p in plates) or len(plates) != len(set(plates))):
            raise ValueError
    except (KeyError, TypeError, ValueError, OSError):
        raise ValueError("Missing, changed or stale slice. Slice this project again first.") from None
    if plate is not None and plate not in info["plates"]:
        raise ValueError(f"Plate {plate} isn't in the current slice. Slice that plate first.")
    return out, info["sha256"]
