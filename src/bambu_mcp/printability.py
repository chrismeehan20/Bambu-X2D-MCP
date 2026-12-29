"""Bounded plate geometry measurements for planning, before loading a printer."""
from __future__ import annotations

from collections import Counter

import numpy as np

from .threemf import NOZZLE_NAMES, Project

# Count repeated instances too. A single mesh can be used many times in an archive.
MAX_TRIANGLES = 600_000
MAX_VERTICES = 750_000
MAX_COMPONENTS = 128
MAX_SAMPLES = 32
MAX_HITS = 16_384


def plate_objects(project: Project, plate: int):
    if type(plate) is not int or not 1 <= plate <= project.plate_count():
        raise ValueError("Select one existing plate, starting at 1")
    objects = [o for o in project.objects() if o.printable and o.plate == plate]
    if not objects:
        raise ValueError(f"No printable objects on plate {plate}")
    if len(objects) > 64 or sum(len(o.components) for o in objects) > MAX_COMPONENTS:
        raise ValueError(f"Split the plate for analysis. The limit is 64 objects and {MAX_COMPONENTS} components.")
    vertices = triangles = 0
    for obj in objects:
        for mesh, _, _ in project.meshes_of(obj):
            vertices += len(mesh.vertices)
            triangles += len(mesh.triangles)
            if triangles > MAX_TRIANGLES or vertices > MAX_VERTICES:
                raise ValueError(f"Simplify the mesh for analysis or split the plate. The analysis limits are "
                                 f"{MAX_TRIANGLES} triangles and {MAX_VERTICES} vertices per plate.")
    return objects


def _edge_counts(faces, vertex_count):
    # Encode each unoriented edge in one integer. Opposite winding must cancel on both sides.
    start, end = faces.reshape(-1), faces[:, [1, 2, 0]].reshape(-1)
    keys = np.minimum(start, end) * np.int64(vertex_count) + np.maximum(start, end)
    ids, counts = np.unique(keys, return_inverse=True, return_counts=True)[1:]
    direction = np.bincount(ids, weights=np.sign(end - start))
    return {"boundary_edges": int(np.sum(counts == 1)), "nonmanifold_edges": int(np.sum(counts > 2)),
            "winding_conflicts": int(np.sum((counts == 2) & (direction != 0)))}


def _sample(mask, areas):
    """Deterministic surface-area stratification limits work on densely tessellated parts."""
    indices = np.flatnonzero(mask)
    if len(indices) <= MAX_SAMPLES:
        return indices
    cumulative = np.cumsum(areas[indices])
    targets = (np.arange(MAX_SAMPLES) + 0.5) * cumulative[-1] / MAX_SAMPLES
    return indices[np.unique(np.searchsorted(cumulative, targets))]


def _probe(tri, normal, eligible, areas, *, downward=False, limit):
    """Shoot short segments from sampled face centers. Keep the closest opposing surface."""
    indices = _sample(eligible, areas)
    if not len(indices):
        return 0, [], 0
    lower, upper = tri.min(axis=1), tri.max(axis=1)
    distances, skipped = [], 0
    for i in indices:
        origin = tri[i].mean(axis=0)
        ray = np.array([0., 0., -1.]) if downward else -normal[i]
        end = origin + limit * ray
        lo, hi = np.minimum(origin, end) - 1e-6, np.maximum(origin, end) + 1e-6
        mask = (lower[:, 0] <= hi[0]) & (upper[:, 0] >= lo[0])
        for axis in (1, 2):
            mask &= (lower[:, axis] <= hi[axis]) & (upper[:, axis] >= lo[axis])
        if np.count_nonzero(mask) > MAX_HITS:
            skipped += 1
            continue
        # Intersect the segment with the triangle plane, then test all three half-spaces.
        # Wall rays travel out of the solid, clearance rays travel into the surface below it.
        denom = normal[mask] @ ray
        facing = denom < -0.1 if downward else denom > 0.5
        if not facing.any():
            continue
        faces = tri[mask][facing]
        n = normal[mask][facing]
        t = np.einsum("ij,ij->i", n, faces[:, 0] - origin) / denom[facing]
        keep = (t > 1e-5) & (t < limit - 1e-6)
        if not keep.any():
            continue
        hits = origin + t[:, None] * ray
        raw = np.cross(faces[:, 1] - faces[:, 0], faces[:, 2] - faces[:, 0])
        for k in range(3):
            a, b = faces[:, k], faces[:, (k + 1) % 3]
            keep &= np.einsum("ij,ij->i", raw, np.cross(b - a, hits - a)) >= -1e-9
        if keep.any():
            distances.append(float(t[keep].min()))
    return len(indices) - skipped, distances, skipped


def _measure(mesh, matrix, diameter):
    points = mesh.vertices @ matrix[:3, :3].T + matrix[:3, 3]
    if not np.isfinite(points).all() or np.max(np.abs(points)) > 1e6:
        raise ValueError("Invalid geometry or placement far outside the workspace")
    tri = points[mesh.triangles]
    cross = np.cross(tri[:, 1] - tri[:, 0], tri[:, 2] - tri[:, 0])
    magnitude = np.linalg.norm(cross, axis=1)
    areas = magnitude * 0.5
    normals = cross / np.maximum(magnitude[:, None], 1e-12)
    # Reversed meshes and mirrored placements otherwise invert the downward face test.
    if np.einsum("ij,ij->", cross, tri[:, 0] - points[0]) < 0:
        normals *= -1
    on_bed = (normals[:, 2] < 0) & np.all(np.abs(tri[:, :, 2]) <= 0.02, axis=1)
    underside = (normals[:, 2] < -np.sqrt(0.5) - 1e-6) & ~on_bed
    result = Counter(triangles=len(tri), degenerate_triangles=int(np.sum(magnitude < 1e-10)),
                     contact_mm2=float(np.abs(cross[on_bed, 2]).sum() / 2),
                     overhang_mm2=float(areas[underside].sum()))
    thin, gaps = [], []
    edges = _edge_counts(mesh.triangles, len(points))
    result.update(edges)
    if any(edges.values()) or result["degenerate_triangles"]:
        result["unprobed_parts"] = 1
    else:
        walls = np.abs(normals[:, 2]) <= np.sqrt(0.5)
        sampled, thin, skipped = _probe(tri, normals, walls, areas, limit=diameter * 2)
        result.update(wall_samples=sampled, thin_samples=len(thin), skipped_samples=skipped)
        sampled, gaps, skipped = _probe(tri, normals, underside, areas, downward=True, limit=6.)
        result.update(clearance_samples=sampled, tight_clearances=len(gaps), skipped_samples=skipped)
    return result, thin, gaps


def reach(project, obj, lo, hi):
    """Return nozzle reach for the object's base filament, irrespective of supports or painting."""
    slot = max(1, int(obj.settings.get("extruder") or 1))
    mapping = project.filament_nozzles(obj.plate)
    if slot > len(mapping):
        raise ValueError(f"Object {obj.id} uses a missing filament slot")
    offset = np.array([*project.plate_origin(obj.plate), 0.])
    low, high = lo - offset, hi - offset
    reachable = []
    for nozzle in range(1, project.nozzle_count + 1):
        x0, y0, x1, y1 = project.nozzle_area(nozzle)
        if (low[0] >= x0 - 0.01 and low[1] >= y0 - 0.01 and low[2] >= -0.01 and
                high[0] <= x1 + 0.01 and high[1] <= y1 + 0.01 and high[2] <= project.nozzle_height(nozzle) + 0.01):
            reachable.append(NOZZLE_NAMES[nozzle])
    side = None if project.auto_nozzles(obj.plate) else NOZZLE_NAMES[mapping[slot - 1]]
    return {"slot": slot, "nozzle": side or "auto", "reachable_by": reachable,
            "within_reach": side in reachable if side else None}


def analyze(project: Project, plate: int):
    objects = plate_objects(project, plate)
    diameters = [float(n) for n in project.settings.get("nozzle_diameter") or []]
    if not 1 <= len(diameters) <= 2 or not all(0.05 <= n <= 2 for n in diameters):
        raise ValueError("Choose a valid nozzle preset before analysis")
    rows, boxes, overlaps = [], [], []
    for obj in objects:
        lo, hi = project.bbox(obj)
        bounds = reach(project, obj, lo, hi)
        diameter = max(diameters) if bounds["nozzle"] == "auto" else diameters[int(bounds["nozzle"] == "auxiliary")]
        counts, thin, gaps = Counter(), [], []
        for mesh, transform, _ in project.meshes_of(obj):
            result, walls, clearances = _measure(mesh, transform, diameter)
            counts.update(result)
            thin.extend(walls)
            gaps.extend(clearances)
        for key in ("contact_mm2", "overhang_mm2"):
            counts[key] = round(counts[key], 3)
        size = hi - lo
        caution = []
        if not bounds["reachable_by"] or bounds["within_reach"] is False:
            caution.append("Move or rotate the object into nozzle reach.")
        if counts["contact_mm2"] < 1 or size[2] ** 2 > 16 * counts["contact_mm2"]:
            caution.append("Small bed contact relative to height. Check the first layer and consider a brim.")
        if counts["overhang_mm2"] > 1:
            caution.append("Inspect steep undersides for bridging or support needs.")
        if counts["unprobed_parts"]:
            caution.append("Open, degenerate or inconsistently wound mesh. Repair before evaluating wall thickness.")
        if counts["skipped_samples"]:
            caution.append("Some sample rays crossed too many triangles to evaluate.")
        if thin:
            caution.append("Wall samples below two nozzle diameters. Check wall paths and consider a thicker design.")
        if gaps:
            caution.append("Clearance below an underside is under 6 mm. Check access before generating support there.")
        row = {"id": obj.id, "name": obj.name[:160], "instance_id": obj.instance_id,
               "size_xyz_mm": size.round(3).tolist(), **bounds, **counts, "warnings": caution}
        row.update(wall_threshold_mm=round(2 * diameter, 3),
                   min_thin_wall_mm=round(min(thin), 4) if thin else None,
                   min_tight_clearance_mm=round(min(gaps), 4) if gaps else None,
                   support_removal_risk="review" if gaps or (thin and counts["overhang_mm2"] > 1)
                   else "unknown" if counts["unprobed_parts"] or counts["skipped_samples"] else "no sampled concern")
        for other, a, b in boxes:
            if np.all(np.minimum(hi, b) - np.maximum(lo, a) > 0.01):
                overlaps.append([other, obj.id])
        boxes.append((obj.id, lo, hi))
        rows.append(row)
    return {"plate": plate, "objects": rows, "possible_overlaps": overlaps[:20], "overlap_count": len(overlaps),
            "limitations": "Geometric estimates on separate positive parts. Overhangs exceed 45 degrees from vertical. "
            "Bounds can overlap without a collision. Nozzle reach uses the base filament only. "
            "Samples can miss features, cuts, joints and enclosed supports. Check Studio's toolpaths."}
