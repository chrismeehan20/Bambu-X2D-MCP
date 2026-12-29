"""Slice explicit alternatives privately and return reproducible edits, never a print artifact."""
from __future__ import annotations

import copy
import math
import re
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

from . import control, debuglog, printability, slicer, workspace
from .threemf import Project, rot_matrix, translate

PER_SLICE_SECONDS = 120
BUDGET_SECONDS = 720
SUPPORTS = {"current": {}, "off": {"enable_support": 0},
            "normal": {"enable_support": 1, "support_type": "normal(auto)"},
            "tree": {"enable_support": 1, "support_type": "tree(auto)"}}
PRIORITIES = ("balanced", "time", "material", "supports")


@dataclass(frozen=True)
class Option:
    name: str
    settings: dict
    rotation: tuple[str, str, int] | None = None

    def edits(self, project):
        edits = []
        if self.rotation:
            ref, axis, degrees = self.rotation
            edits.append({"tool": "rotate_object", "arguments": {"project": project, "object": ref,
                                                                  "axis": axis, "degrees": degrees}})
        if self.settings:
            edits.append({"tool": "set_settings", "arguments": {"project": project, "settings": self.settings}})
        return edits


def _support(mode):
    if not isinstance(mode, str) or mode not in SUPPORTS:
        raise ValueError("Choose current, off, normal or tree for supports")
    return SUPPORTS[mode].copy()


def alternatives(supports=None, variants=None):
    if variants is None:
        if supports is None:
            supports = ["current", "normal", "tree"]
        if not isinstance(supports, list) or not 2 <= len(supports) <= 4:
            raise ValueError("Compare two to four distinct support choices")
        result = [Option(mode, _support(mode)) for mode in supports]
        if len(set(supports)) != len(supports):
            raise ValueError("Use distinct support choices")
        return result
    if supports is not None or not isinstance(variants, list) or not 1 <= len(variants) <= 4:
        raise ValueError("Use one to four variants, without a separate supports list")
    result = [Option("current", {})]
    for i, raw in enumerate(variants, 1):
        if not isinstance(raw, dict) or not raw or set(raw) - {"supports", "layer_height", "wall_loops",
                                                               "sparse_infill_density"}:
            raise ValueError("Variants allow supports, layer_height, wall_loops and sparse_infill_density only")
        values = raw.copy()
        values.update(_support(values.pop("supports", "current")))
        if "wall_loops" in values and (type(values["wall_loops"]) is not int or not 1 <= values["wall_loops"] <= 20):
            raise ValueError("wall_loops must be an integer between 1 and 20")
        if "layer_height" in values:
            height = values["layer_height"]
            if type(height) not in (int, float) or not 0.02 <= height <= 0.8:
                raise ValueError("Use a numeric layer_height in mm from 0.02 to 0.8")
        if "sparse_infill_density" in values:
            density = values["sparse_infill_density"]
            if not isinstance(density, str) or not re.fullmatch(r"(?:100|[1-9]?[0-9])%", density):
                raise ValueError("Use a whole percentage for sparse_infill_density, e.g. 15%")
        if any(o.settings == values for o in result):
            raise ValueError("Use distinct variants. The current settings are already included.")
        result.append(Option(f"variant_{i}", values))
    return result


def orientations(project, plate, ref, supports):
    settings = _support(supports)
    objects = printability.plate_objects(project, plate)
    if not ref:
        if len(objects) != 1:
            raise ValueError("Choose which object to rotate on this plate")
        ref = objects[0].id
    obj = project.find(ref)
    if not obj.printable or obj.plate != plate:
        raise ValueError("Choose a printable object on the selected plate")
    result = [Option("original_orientation", settings)]
    for axis, degrees in (("x", 90), ("x", -90), ("x", 180), ("y", 90), ("y", -90)):
        result.append(Option(f"{axis}{degrees:+}", settings, (obj.id, axis, degrees)))
    return result


def _candidate(source, option):
    # Preserve the reviewed bytes. Only the XML trees, configuration and file index are mutable.
    project = copy.copy(source)
    project.files = source.files.copy()
    project.model = copy.deepcopy(source.model)
    project.msettings = copy.deepcopy(source.msettings)
    project.settings = copy.deepcopy(source.settings)
    if option.rotation:
        ref, axis, degrees = option.rotation
        lo, hi = project.bbox(project.find(ref))
        center = (lo + hi) / 2
        project.apply_world(ref, translate(*center) @ rot_matrix(axis, degrees) @ translate(*-center))
    for key, value in option.settings.items():
        project.set_setting(key, value)
    return project


def _measure(project, plate, option, deadline, event_findings, overview):
    parts = overview["objects"]
    if option.rotation and overview["overlap_count"]:
        raise ValueError("Bounding boxes overlap. Separate the objects before comparing rotations.")
    if any(not p["reachable_by"] or p["within_reach"] is False for p in parts):
        raise ValueError("An object extends beyond its nozzle's reach. Check analyze_printability.")
    project.declare_nozzles()
    tower = project.place_prime_tower(plate)
    with tempfile.TemporaryDirectory(prefix="x2d_compare_") as folder:
        src = project.save(Path(folder) / "input.3mf")
        dest = Path(folder) / "result.gcode.3mf"
        remaining = int(deadline - time.monotonic())
        if remaining <= 0:
            raise ValueError("Comparison time budget exhausted")
        report = slicer.slice_project(src, dest, plate, timeout=min(PER_SLICE_SECONDS, remaining))
        workspace.validate_plates(project, report, plate)
        row = next(p for p in report["plates"] if p["plate"] == plate)
        problems, unverified, _ = event_findings(project, dest, plate)
        if problems or unverified:
            raise ValueError(" ".join(problems + unverified))
    for part, limit in control.LIMITS.items():
        if (row["toolpath"].get(f"{part}_max_c") or 0) > limit:
            raise ValueError(f"Temperature exceeds the connector limit for {part}")
    if not row["print_time_seconds"] or not row["filament_grams"] or not math.isfinite(row["support_extrusion_mm"]):
        raise ValueError("Missing or invalid Studio estimates")
    nozzles = {f["slot"]: f["nozzle"] for f in row["filaments"]}
    if any(nozzles.get(p["slot"]) and nozzles[p["slot"]] not in p["reachable_by"] for p in parts):
        raise ValueError("Studio assigned an object to a nozzle that cannot reach it")
    concerns = []
    if overview["overlap_count"]:
        concerns.append("Check overlapping bounding boxes in the preview.")
    if tower and tower.get("problem"):
        concerns.append(tower["problem"])
    if any(p["contact_mm2"] < 1 or p["size_xyz_mm"][2] ** 2 > 16 * p["contact_mm2"] for p in parts):
        concerns.append("At least one object has little flat contact relative to its height. Check its first layer.")
    overhang = sum(p["overhang_mm2"] for p in parts)
    if overhang > 1 and not row["supports_generated"]:
        concerns.append("Steep undersides without support extrusion. Verify bridges and unsupported spans.")
    if option.rotation and project.layer_events(plate):
        concerns.append("Rotation can change what happens at a chosen layer height. Recheck all layer events.")
    risks = {p["support_removal_risk"] for p in parts}
    risk = "review" if "review" in risks else "unknown" if "unknown" in risks else "no sampled concern"
    if any(p.get("unprobed_parts") for p in parts):
        concerns.append("Mesh defects affect geometric estimates. Run analyze_printability before proceeding.")
    if risk == "review" and row["supports_generated"]:
        concerns.append("Check support access near thin walls or tight gaps. See analyze_printability for details.")
    warnings = [debuglog.redact_str(str(w["msg"]))[:300] for w in row["warnings"][:10]]
    if len(warnings) < len(row["warnings"]):
        warnings.append("Additional Studio warnings were truncated.")
    return {**{key: row[key] for key in ("print_time", "print_time_seconds", "filament_grams", "support_layers",
                                          "supports_generated", "support_extrusion_mm", "layers")},
            "support_removal_risk": risk if row["supports_generated"] else "no support generated",
            "nozzles": {str(k): v for k, v in nozzles.items()}, "overhang_mm2": round(overhang, 3),
            "contact_mm2": round(sum(p["contact_mm2"] for p in parts), 3), "review": concerns,
            "studio_warnings": warnings}


def _rank(rows, priority):
    # Compare ratios to the best observed value. Zero support is meaningful, so use a bounded fraction.
    fastest = min(r["print_time_seconds"] for r in rows)
    lightest = min(r["filament_grams"] for r in rows)
    most_support = max(r["support_extrusion_mm"] for r in rows) or 1
    most_contact = max(r["contact_mm2"] for r in rows) or 1
    most_overhang = max(r["overhang_mm2"] for r in rows) or 1

    def key(r):
        t = r["print_time_seconds"] / fastest
        g = r["filament_grams"] / lightest
        support = r["support_extrusion_mm"] / most_support
        contact = r["contact_mm2"] / most_contact
        overhang = r["overhang_mm2"] / most_overhang
        balanced = t + g + 0.35 * support + 0.15 * (1 - contact + overhang)
        primary = {"time": t, "material": g, "supports": support, "balanced": balanced}[priority]
        return (bool(r["review"]), primary, balanced)

    return sorted(rows, key=key)


def compare(name, source, plate, options, priority, verify, event_findings):
    if priority not in PRIORITIES:
        raise ValueError("Choose balanced, time, material or supports")
    deadline = time.monotonic() + BUDGET_SECONDS
    rows, rejected = [], []
    geometry = {}
    for option in options:
        try:
            if time.monotonic() >= deadline:
                raise ValueError("Comparison time budget exhausted")
            candidate = _candidate(source, option)
            verify(candidate)
            # The permitted process settings leave the geometry and nozzle reach unchanged.
            if option.rotation not in geometry:
                geometry[option.rotation] = printability.analyze(candidate, plate)
            metrics = _measure(candidate, plate, option, deadline, event_findings, geometry[option.rotation])
            rows.append({"name": option.name, "edits": option.edits(name), **metrics})
        except (slicer.SlicerError, ValueError) as exc:
            rejected.append({"name": option.name, "reason": debuglog.redact_str(str(exc))[:800]})
    ranked = _rank(rows, priority) if rows else []
    best = ranked[0] if ranked and not ranked[0]["review"] else None
    return {"project": name, "plate": plate, "priority": priority, "ranked": ranked, "rejected": rejected,
            "suggested": best["name"] if best else None,
            "guidance": "Studio time and grams are estimates. Support extrusion measures filament travel in support "
            "moves. Contact and overhang are geometric estimates. Check warnings, strength and surface finish. "
            "No edits or print approvals were made. Apply only the chosen edits, inspect the preview, then slice "
            "and check_print. Settings affect the whole project and object overrides can take precedence."}
