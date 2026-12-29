"""Render a plate preview PNG so Claude (and you) can see the layout."""
from __future__ import annotations

import io
import math
import re
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402
import numpy as np  # noqa: E402
from matplotlib.collections import LineCollection, PolyCollection  # noqa: E402
from mpl_toolkits.mplot3d.art3d import Poly3DCollection  # noqa: E402

from . import slicer, toolpath  # noqa: E402
from .threemf import NOZZLE_NAMES, Project  # noqa: E402

COLORS = ["#4C9BE8", "#F0A030", "#5BBE6B", "#D9534F", "#9B6BD6", "#3FBFBF", "#D67BB0", "#8C8C3A"]
MAX_TRIS = 40000


def render_plate(project: Project, out: Path, highlight: str | None = None, plate: int = 1) -> Path:
    if plate not in project._plates():
        raise ValueError(f"No plate {plate}")
    fig = plt.figure(figsize=(13, 6.2), dpi=90)
    try:
        _draw_plate(project, fig, highlight, plate)
        fig.tight_layout()
        fig.savefig(out)
    finally:
        plt.close(fig)
    return out


def _draw_plate(project: Project, fig, highlight: str | None, plate: int) -> None:
    objs = [o for o in project.objects() if (o.plate or 1) == plate]
    ox, oy = project.plate_origin(plate)
    shift = np.array([ox, oy, 0.0])
    nozzles = project.filament_nozzles(plate)
    automatic = project.nozzle_count > 1 and project.auto_nozzles(plate)
    budget = max(1, MAX_TRIS // max(1, sum(len(o.components) for o in objs)))
    ax3 = fig.add_subplot(1, 2, 1, projection="3d")
    ax2 = fig.add_subplot(1, 2, 2)
    bx, by = project.bed
    zmax = 10.0
    ax2.add_patch(plt.Rectangle((0, 0), bx, by, fill=True, fc="#EEEEEE", ec="#555555"))
    if project.nozzle_count > 1:  # the strip the auxiliary nozzle can't reach
        ax2.add_patch(plt.Rectangle((0, 0), project.shared_area()[0], by, fc="#D9D9D9", ec="none", hatch="///", lw=0))
    if str(project.settings.get("enable_prime_tower")) == "1" and (
            len(project.filaments_used(plate)) > 1 or project.has_painted_filaments()):
        try:
            tx, ty = (float(project.settings[k][plate - 1]) for k in ("wipe_tower_x", "wipe_tower_y"))
            ax2.add_patch(plt.Rectangle((tx, ty), 35, 35, fill=False, ec="#555555", ls=":"))
            ax2.text(tx + 17, ty + 17, "prime tower\n(approx.)", ha="center", va="center", fontsize=6)
        except (KeyError, IndexError, ValueError):
            pass
    light = np.array([0.4, -0.5, 0.8])
    light /= np.linalg.norm(light)
    extents = []
    for i, o in enumerate(objs):
        base = np.array(matplotlib.colors.to_rgb(COLORS[i % len(COLORS)]))
        if highlight and highlight.lower() not in o.name.lower() and highlight != o.id:
            base = base * 0.35 + 0.65 * np.array([0.8, 0.8, 0.8])
        for mesh, m, subtype in project.meshes_of(o, include_modifiers=True):
            v = (np.c_[mesh.vertices, np.ones(len(mesh.vertices))] @ m.T)[:, :3] - shift
            step = max(1, int(np.ceil(len(mesh.triangles) / budget)))
            tri = v[mesh.triangles[::step]]
            n = np.cross(tri[:, 1] - tri[:, 0], tri[:, 2] - tri[:, 0])
            n /= np.linalg.norm(n, axis=1, keepdims=True) + 1e-12
            shade = 0.45 + 0.55 * np.clip(n @ light, 0, 1)
            if subtype == "normal_part":
                fc = np.clip(base[None, :] * shade[:, None], 0, 1)
                ax3.add_collection3d(Poly3DCollection(tri, facecolors=fc, edgecolor="none"))
                ax2.add_collection(PolyCollection(tri[:, :, :2], facecolor=base * 0.75 + 0.25,
                                                  edgecolor="none", antialiased=False))
            else:
                col = {"support_blocker": "#E03030", "support_enforcer": "#20A040"}.get(subtype, "#A0A0A0")
                ax3.add_collection3d(Poly3DCollection(tri, facecolors=col, edgecolor="none", alpha=0.25))
            zmax = max(zmax, float(v[:, 2].max()))
        # top-down silhouette
        wv = project.world_vertices(o) - shift
        if len(wv):
            lo, hi = wv.min(0), wv.max(0)
            extents.extend([lo, hi])
            pts = wv[:, :2]
            if len(pts) > 20000:
                pts = pts[::int(np.ceil(len(pts) / 20000))]
            ax2.scatter(pts[:, 0], pts[:, 1], s=0.3, color=COLORS[i % len(COLORS)])
            slot = max(1, int(o.settings.get("extruder") or 1))
            nozzle = nozzles[slot - 1] if slot <= len(nozzles) and not automatic else 1
            x0, y0, x1, y1 = project.nozzle_area(nozzle)
            outside = (o.plate is None or slot > len(nozzles) or lo[0] < x0 - 0.01 or lo[1] < y0 - 0.01 or
                       hi[0] > x1 + 0.01 or hi[1] > y1 + 0.01 or lo[2] < -0.01 or
                       hi[2] > project.nozzle_height(nozzle) + 0.01)
            ax2.add_patch(plt.Rectangle((lo[0], lo[1]), hi[0] - lo[0], hi[1] - lo[1], fill=False,
                                        ec="red" if outside else "#333333", lw=1, ls="--"))
            tool = "auto" if automatic else NOZZLE_NAMES.get(nozzle, "unknown")
            ref = o.id if o.instance_id == "0" else f"{o.id} / instance {o.instance_id}"
            label = f"[{ref}] {o.name[:28]} ({tool if o.printable else 'disabled'})"
            ax2.text((lo[0] + hi[0]) / 2, (hi[1] + lo[1]) / 2, label, ha="center", va="center",
                     fontsize=7, parse_math=False, bbox=dict(facecolor="white", edgecolor="none", alpha=0.82, pad=2))
    # Bounding extrema are enough for the viewport, avoid a second copy of all meshes.
    allv = np.array(extents or [[0, 0, 0], [bx, by, 10]])
    lo3, hi3 = allv.min(0), allv.max(0)
    span = max(hi3[0] - lo3[0], hi3[1] - lo3[1], 60) / 2 + 10
    cx, cy = (lo3[0] + hi3[0]) / 2, (lo3[1] + hi3[1]) / 2
    x0, x1 = max(0, cx - span), min(bx, cx + span)
    y0, y1 = max(0, cy - span), min(by, cy + span)
    if x0 < x1 and y0 < y1:
        bed = np.array([[x0, y0, 0], [x1, y0, 0], [x1, y1, 0], [x0, y1, 0]])
        surface = Poly3DCollection([bed], facecolor="#DDDDDD", edgecolor="#777777", alpha=0.6)
        surface.set_sort_zpos(-span * 5)  # draw the plate behind, never across, the part
        ax3.add_collection3d(surface)
    ax3.set_xlim(cx - span, cx + span)
    ax3.set_ylim(cy - span, cy + span)
    zt = max(zmax, span * 0.5)
    ax3.set_zlim(0, zt)
    ax3.set_box_aspect((1, 1, zt / (2 * span)))
    ax3.view_init(elev=28, azim=-60)
    ax3.set_xlabel("X")
    ax3.set_ylabel("Y")
    ax3.set_title("3D view (green = support enforcer, red = blocker)", fontsize=9)
    ax2.set_xlim(-10, bx + 10)
    ax2.set_ylim(-10, by + 10)
    ax2.set_aspect("equal")
    ax2.set_title("Top view in mm (red = out of reach, hatched = main nozzle only)", fontsize=9)
    ax2.grid(True, alpha=0.3)


# ---------------------------------------------------------------- finished slices
_MOVE = re.compile(rb"([XYZEIJ])(-?\d*\.?\d+)")
_LAYERS, _SEGMENTS = 60, 120_000


def _sample_layers(raw_lines, path: toolpath.Toolpath):
    """Retain only a bounded sample, even for a single very dense layer. Never connect across omitted moves."""
    count = len(path.layers)
    wanted = {round(i) for i in np.linspace(0, count - 1, min(_LAYERS, count))}
    budget = _SEGMENTS // max(1, len(wanted))
    layers = []
    layer = -1
    tool = 0
    pos = (None, None)
    absolute_e, last_e = False, 0.0
    drawing = False
    stroke = None
    for line in raw_lines:
        raw = line.lstrip()
        if line.startswith(b"; Z_HEIGHT:"):
            layer += 1
            drawing = layer in wanted
            if drawing:
                paths = []
                layers.append((paths, path.layers[layer]))
                step = max(1, math.ceil(2 * path.extrusions[layer] / budget))
                move = points = 0
                stroke = None
            continue
        if raw.startswith(b"T") and (number := re.match(rb"T(\d{1,2})\b", raw)):
            tool = int(number[1])
            stroke = None
            continue
        if raw.startswith((b"M82", b"M83")) and re.match(rb"M8[23](?:[;\s]|$)", raw):
            absolute_e = raw[2:3] == b"2"
        if raw.startswith(b"G92 ") and (e := toolpath._EXTRUDE.search(raw.partition(b";")[0])):
            last_e = float(e[1])
        if raw[:3] not in (b"G0 ", b"G1 ", b"G2 ", b"G3 "):
            continue
        if not drawing and not absolute_e:
            pos = (None, None)
            continue
        v = {k: float(n) for k, n in _MOVE.findall(raw.partition(b";")[0])}
        if any(not math.isfinite(n) or abs(n) > 1e7 for n in v.values()):
            raise ValueError("Invalid coordinates in toolpath preview")
        x, y = v.get(b"X", pos[0]), v.get(b"Y", pos[1])
        pushed = v.get(b"E", 0)
        if absolute_e:
            pushed = v.get(b"E", last_e) - last_e
        last_e += pushed
        if b"X" in v or b"Y" in v:
            if drawing and pushed > 0 and None not in pos and points < budget - 1:
                move += 1
                if (move - 1) % step:
                    stroke = None
                else:
                    if stroke is None:
                        stroke = [pos]
                        paths.append((tool, stroke))
                        points += 1
                    if raw[1:2] in b"23" and (b"I" in v or b"J" in v) and points + 7 <= budget:
                        cx, cy = pos[0] + v.get(b"I", 0), pos[1] + v.get(b"J", 0)
                        r = math.hypot(pos[0] - cx, pos[1] - cy)
                        a, b = math.atan2(pos[1] - cy, pos[0] - cx), math.atan2(y - cy, x - cx)
                        turn = ((b - a) % math.tau or math.tau) if raw[1:2] == b"3" else -((a - b) % math.tau or math.tau)
                        stroke.extend((cx + r * math.cos(a + turn * t / 7), cy + r * math.sin(a + turn * t / 7))
                                      for t in range(1, 7))
                        points += 6
                    stroke.append((x, y))
                    points += 1
            else:
                stroke = None
            pos = (x, y)
    return layers


def render_toolpath(sliced: Path, plate: int) -> bytes:
    """What a finished slice will lay down, from the side and from above. Sample the toolpath as it streams."""
    with toolpath.scanner(sliced) as (archive, scan):
        path = scan(plate)
        root = slicer.slice_metadata(archive)
        layers = _sample_layers(toolpath.lines(archive, plate), path)
    colours = {}
    for pl in root.findall("plate"):
        if any(m.get("key") == "index" and m.get("value") == str(plate) for m in pl.findall("metadata")):
            colours = {int(f.get("id") or 1) - 1: f.get("color") or "" for f in pl.findall("filament")}
    if not any(lines for lines, _ in layers):
        raise ValueError(f"Plate {plate} has nothing to draw")

    def shade(number: int, amount: float):
        c = next(iter(colours.values())) if len(colours) == 1 else colours.get(number, "")
        rgb = np.array(matplotlib.colors.to_rgb(c[:7])) if re.fullmatch(r"#[0-9A-Fa-f]{6,8}", c) else np.array([0, 0.68, 0.26])
        # Black and white filament both have to show against the page.
        rgb = np.clip(rgb, 0.12, 0.88)
        return tuple(np.clip(rgb * (0.7 + 0.3 * amount), 0, 1))

    fig, (side, top) = plt.subplots(1, 2, figsize=(13, 6.2), dpi=90)
    try:
        for i, (lines, z_mm) in enumerate(layers):
            z_mm = z_mm or 0.0
            amount = i / max(1, len(layers) - 1)
            for number in sorted({t for t, _ in lines}):
                paths = [np.array(p) for t, p in lines if t == number]
                tilted = [np.c_[(p[:, 0] - p[:, 1]) * 0.866, (p[:, 0] + p[:, 1]) * 0.35 + z_mm] for p in paths]
                side.add_collection(LineCollection(tilted, colors=[shade(number, amount)], linewidths=0.7, zorder=i))
                top.add_collection(LineCollection(paths, colors=[shade(number, amount)], linewidths=0.5, zorder=i))
        side.autoscale_view()
        side.set_aspect("equal")
        side.axis("off")
        side.set_title(f"Sampled toolpath, {len(layers)} of {len(path.layers)} layers", fontsize=10)
        top.add_patch(plt.Rectangle((0, 0), 256, 256, fill=False, ec="#555555"))
        top.set_xlim(-5, 261)
        top.set_ylim(-5, 261)
        top.set_aspect("equal")
        top.set_title(f"Plate {plate} from above, front at the bottom", fontsize=10)
        fig.tight_layout()
        out = io.BytesIO()
        fig.savefig(out, format="png")
        return out.getvalue()
    finally:
        plt.close(fig)
