#!/usr/bin/env python3
"""ChromaBudget — a 3MF color-fragmentation auditor + micro-island cleaner.

Multi-toolhead printers (e.g. the 4-toolhead Snapmaker U1) pay for every
toolchange in time and purge waste.  A model whose colors are shattered into
dozens of tiny isolated "islands" forces the slicer to swap tools again and
again for a few square millimetres of plastic.  ChromaBudget measures that
fragmentation directly from the 3MF mesh — per-color triangle counts and
surface area, connected components per color, color-boundary edges, and a
fragmentation score — and can merge micro-islands into the neighbouring
color they share the longest boundary with.

Python 3 standard library only.  No dependencies, no network.

Usage:
    chromabudget.py audit  file.3mf [--json] [--html report.html]
    chromabudget.py clean  in.3mf out.3mf [--max-triangles N] [--max-area MM2]
    chromabudget.py demo   [output.3mf]

Safety: `clean` never overwrites its input, preserves every other zip entry
byte-for-byte, and only rewrites pid/pindex attributes on <triangle> tags in
the model XML.  Always audit first and print from the cleaned copy only after
eyeballing it in your slicer.
"""

from __future__ import annotations

import argparse
import html as html_mod
import io
import json
import math
import os
import random
import re
import sys
import tempfile
import zipfile
import xml.etree.ElementTree as ET
from collections import Counter, defaultdict
from dataclasses import dataclass, field

__version__ = "1.0.0"

MODEL_PATH = "3D/3dmodel.model"

# 3MF <model unit="..."> -> millimetres per unit.
UNIT_TO_MM = {
    "micron": 0.001,
    "millimeter": 1.0,
    "centimeter": 10.0,
    "inch": 25.4,
    "foot": 304.8,
    "meter": 1000.0,
}

DEFAULT_MAX_TRIANGLES = 8
DEFAULT_MAX_AREA = 6.0  # mm^2
DEFAULT_MAX_ROUNDS = 100


class ChromaBudgetError(Exception):
    """User-facing error (bad file, unsafe request, ...)."""


# --------------------------------------------------------------------------
# Data model
# --------------------------------------------------------------------------

@dataclass
class ColorEntry:
    """One entry of a basematerials / colorgroup resource."""
    pid: str
    pindex: int
    hex: str | None = None      # normalised '#RRGGBB' (alpha dropped) or None
    name: str | None = None

    @property
    def key(self) -> str:
        """Identity used for grouping: same hex = same tool, wherever defined."""
        return self.hex if self.hex else f"pid:{self.pid}:{self.pindex}"


UNCOLORED = "uncolored"


@dataclass
class Triangle:
    obj_index: int              # index into Model.objects
    obj_id: str
    v: tuple[int, int, int]     # vertex indices within the object
    pid: str | None             # effective pid (triangle-level or object-level)
    pindex: int | None          # effective pindex
    own_pid: str | None         # pid literally on the <triangle> tag
    own_pindex: int | None
    paint_color: str | None     # Orca/Bambu paint_color attribute, if present
    area_mm2: float = 0.0
    centroid: tuple[float, float, float] = (0.0, 0.0, 0.0)


@dataclass
class MeshObject:
    obj_id: str
    vertices: list[tuple[float, float, float]] = field(default_factory=list)
    tri_start: int = 0          # first triangle index in Model.triangles
    tri_count: int = 0


@dataclass
class Model:
    path: str
    unit: str = "millimeter"
    unit_scale_mm: float = 1.0
    resources: dict[str, list[ColorEntry]] = field(default_factory=dict)
    objects: list[MeshObject] = field(default_factory=list)
    triangles: list[Triangle] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    # adjacency: list of (tri_i, tri_j, shared_edge_length_mm)
    pairs: list[tuple[int, int, float]] = field(default_factory=list)
    open_edges: int = 0
    nonmanifold_edges: int = 0

    @property
    def paint_count(self) -> int:
        return sum(1 for t in self.triangles if t.paint_color)

    def color_of(self, pid: str | None, pindex: int | None) -> ColorEntry | None:
        if pid is None or pindex is None:
            return None
        entries = self.resources.get(str(pid))
        if entries is None or not (0 <= pindex < len(entries)):
            return None
        return entries[pindex]

    def color_key(self, tri: Triangle) -> str:
        entry = self.color_of(tri.pid, tri.pindex)
        if entry is not None:
            return entry.key
        if tri.pid is not None and tri.pindex is not None:
            return f"pid:{tri.pid}:{tri.pindex}"
        return UNCOLORED


# --------------------------------------------------------------------------
# Parsing
# --------------------------------------------------------------------------

def _local(tag: str) -> str:
    """Strip XML namespace: '{ns}triangle' -> 'triangle'."""
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


def _attr(elem: ET.Element, name: str) -> str | None:
    """Attribute lookup tolerant of namespace prefixes."""
    if name in elem.attrib:
        return elem.attrib[name]
    for k, val in elem.attrib.items():
        if _local(k) == name:
            return val
    return None


def _norm_hex(raw: str | None) -> str | None:
    if not raw:
        return None
    s = raw.strip().lstrip("#")
    if len(s) == 8:            # #RRGGBBAA -> drop alpha
        s = s[:6]
    if len(s) == 3:
        s = "".join(c * 2 for c in s)
    if len(s) != 6 or any(c not in "0123456789abcdefABCDEF" for c in s):
        return None
    return "#" + s.upper()


def parse_model_xml(xml_bytes: bytes, path: str = "<memory>") -> Model:
    try:
        root = ET.fromstring(xml_bytes)
    except ET.ParseError as exc:
        raise ChromaBudgetError(f"{path}: model XML does not parse: {exc}") from exc

    model = Model(path=path)
    unit = (_attr(root, "unit") or "millimeter").lower()
    model.unit = unit
    model.unit_scale_mm = UNIT_TO_MM.get(unit, 1.0)
    if unit not in UNIT_TO_MM:
        model.warnings.append(f"unknown model unit {unit!r}; assuming millimetres")

    # --- resources: basematerials + colorgroup ---------------------------
    for elem in root.iter():
        kind = _local(elem.tag)
        if kind not in ("basematerials", "colorgroup"):
            continue
        rid = _attr(elem, "id")
        if rid is None:
            continue
        entries: list[ColorEntry] = []
        for child in elem:
            ckind = _local(child.tag)
            if kind == "basematerials" and ckind == "base":
                entries.append(ColorEntry(
                    pid=str(rid), pindex=len(entries),
                    hex=_norm_hex(_attr(child, "displaycolor")),
                    name=_attr(child, "name")))
            elif kind == "colorgroup" and ckind == "color":
                entries.append(ColorEntry(
                    pid=str(rid), pindex=len(entries),
                    hex=_norm_hex(_attr(child, "color"))))
        if entries:
            model.resources[str(rid)] = entries

    # --- objects / meshes -------------------------------------------------
    component_objects = 0
    for elem in root.iter():
        if _local(elem.tag) != "object":
            continue
        obj_id = _attr(elem, "id") or "?"
        obj_pid = _attr(elem, "pid")
        obj_pindex_raw = _attr(elem, "pindex")
        obj_pindex = int(obj_pindex_raw) if obj_pindex_raw is not None else None

        mesh = None
        has_components = False
        for child in elem:
            if _local(child.tag) == "mesh":
                mesh = child
            elif _local(child.tag) == "components":
                has_components = True
        if mesh is None:
            if has_components:
                component_objects += 1
            continue

        obj = MeshObject(obj_id=str(obj_id), tri_start=len(model.triangles))
        obj_index = len(model.objects)

        for section in mesh:
            skind = _local(section.tag)
            if skind == "vertices":
                for vtx in section:
                    if _local(vtx.tag) != "vertex":
                        continue
                    try:
                        obj.vertices.append((
                            float(_attr(vtx, "x") or 0.0),
                            float(_attr(vtx, "y") or 0.0),
                            float(_attr(vtx, "z") or 0.0)))
                    except ValueError:
                        obj.vertices.append((0.0, 0.0, 0.0))
            elif skind == "triangles":
                for tri in section:
                    if _local(tri.tag) != "triangle":
                        continue
                    try:
                        v = (int(_attr(tri, "v1")), int(_attr(tri, "v2")),
                             int(_attr(tri, "v3")))
                    except (TypeError, ValueError):
                        continue
                    own_pid = _attr(tri, "pid")
                    own_pindex_raw = _attr(tri, "pindex")
                    own_pindex = (int(own_pindex_raw)
                                  if own_pindex_raw is not None else None)
                    pid = own_pid if own_pid is not None else obj_pid
                    pindex = own_pindex if own_pindex is not None else obj_pindex
                    if pid is not None and pindex is None:
                        pindex = 0
                    model.triangles.append(Triangle(
                        obj_index=obj_index, obj_id=str(obj_id), v=v,
                        pid=str(pid) if pid is not None else None,
                        pindex=pindex,
                        own_pid=str(own_pid) if own_pid is not None else None,
                        own_pindex=own_pindex,
                        paint_color=_attr(tri, "paint_color")))
        obj.tri_count = len(model.triangles) - obj.tri_start
        model.objects.append(obj)

    if component_objects:
        model.warnings.append(
            f"{component_objects} component object(s) reference other objects; "
            "their instances are not expanded — audit covers mesh objects only")

    _compute_geometry(model)
    _build_adjacency(model)

    if model.paint_count:
        model.warnings.append(
            f"{model.paint_count} triangle(s) carry Orca/Bambu paint_color "
            "attributes. Painted segmentation lives in paint_color, not in "
            "pid/pindex, so this audit may undercount color islands and "
            "`clean` will not change what the slicer paints. Re-export with "
            "per-face material assignment, or pass --allow-painted to clean "
            "the pid/pindex layer anyway.")
    missing = sorted({f"pid {t.pid} pindex {t.pindex}" for t in model.triangles
                      if t.pid is not None
                      and model.color_of(t.pid, t.pindex) is None})
    if missing:
        model.warnings.append(
            "triangles reference undefined color resource(s): "
            + ", ".join(missing[:5]) + (" …" if len(missing) > 5 else ""))
    return model


def _compute_geometry(model: Model) -> None:
    s = model.unit_scale_mm
    for tri in model.triangles:
        verts = model.objects[tri.obj_index].vertices
        try:
            a, b, c = verts[tri.v[0]], verts[tri.v[1]], verts[tri.v[2]]
        except IndexError:
            tri.area_mm2 = 0.0
            continue
        ux, uy, uz = b[0] - a[0], b[1] - a[1], b[2] - a[2]
        vx, vy, vz = c[0] - a[0], c[1] - a[1], c[2] - a[2]
        cx, cy, cz = uy * vz - uz * vy, uz * vx - ux * vz, ux * vy - uy * vx
        tri.area_mm2 = 0.5 * math.sqrt(cx * cx + cy * cy + cz * cz) * s * s
        tri.centroid = tuple((a[i] + b[i] + c[i]) / 3.0 * s for i in range(3))


def _build_adjacency(model: Model) -> None:
    """Triangle adjacency via shared edges (within each mesh object)."""
    s = model.unit_scale_mm
    edge_map: dict[tuple[int, int, int], list[int]] = defaultdict(list)
    for idx, tri in enumerate(model.triangles):
        for a, b in ((tri.v[0], tri.v[1]), (tri.v[1], tri.v[2]),
                     (tri.v[2], tri.v[0])):
            key = (tri.obj_index, min(a, b), max(a, b))
            edge_map[key].append(idx)

    pairs: list[tuple[int, int, float]] = []
    open_edges = 0
    nonmanifold = 0
    for (obj_index, a, b), tris in edge_map.items():
        if len(tris) == 1:
            open_edges += 1
            continue
        if len(tris) > 2:
            nonmanifold += 1
        verts = model.objects[obj_index].vertices
        try:
            pa, pb = verts[a], verts[b]
            length = math.dist(pa, pb) * s
        except IndexError:
            length = 0.0
        for i in range(len(tris)):
            for j in range(i + 1, len(tris)):
                pairs.append((tris[i], tris[j], length))
    model.pairs = pairs
    model.open_edges = open_edges
    model.nonmanifold_edges = nonmanifold


def load_3mf(path: str) -> Model:
    if not os.path.isfile(path):
        raise ChromaBudgetError(f"no such file: {path}")
    try:
        with zipfile.ZipFile(path) as zf:
            names = zf.namelist()
            model_name = MODEL_PATH if MODEL_PATH in names else next(
                (n for n in names if n.lower().endswith(".model")), None)
            if model_name is None:
                raise ChromaBudgetError(
                    f"{path}: no 3D/3dmodel.model entry — not a 3MF file?")
            xml_bytes = zf.read(model_name)
    except zipfile.BadZipFile as exc:
        raise ChromaBudgetError(f"{path}: not a zip/3MF archive ({exc})") from exc
    model = parse_model_xml(xml_bytes, path=path)
    if not model.triangles:
        raise ChromaBudgetError(f"{path}: no mesh triangles found")
    return model


# --------------------------------------------------------------------------
# Components + audit
# --------------------------------------------------------------------------

class UnionFind:
    def __init__(self, n: int):
        self.parent = list(range(n))

    def find(self, x: int) -> int:
        root = x
        while self.parent[root] != root:
            root = self.parent[root]
        while self.parent[x] != root:
            self.parent[x], x = root, self.parent[x]
        return root

    def union(self, a: int, b: int) -> None:
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            self.parent[max(ra, rb)] = min(ra, rb)


@dataclass
class Component:
    comp_id: int
    color_key: str
    tri_indices: list[int]
    area_mm2: float
    # neighbour comp_id -> [shared boundary length mm, boundary edge count]
    neighbours: dict[int, list] = field(default_factory=dict)

    @property
    def tri_count(self) -> int:
        return len(self.tri_indices)


def compute_components(model: Model,
                       color_keys: list[str]) -> tuple[list[Component], list[int]]:
    """Connected components of same-color triangles over shared edges."""
    uf = UnionFind(len(model.triangles))
    for i, j, _length in model.pairs:
        if color_keys[i] == color_keys[j]:
            uf.union(i, j)

    groups: dict[int, list[int]] = defaultdict(list)
    for idx in range(len(model.triangles)):
        groups[uf.find(idx)].append(idx)

    comps: list[Component] = []
    comp_of = [0] * len(model.triangles)
    # Deterministic order: by smallest triangle index in the component.
    for members in sorted(groups.values(), key=lambda m: m[0]):
        cid = len(comps)
        for idx in members:
            comp_of[idx] = cid
        comps.append(Component(
            comp_id=cid,
            color_key=color_keys[members[0]],
            tri_indices=members,
            area_mm2=sum(model.triangles[i].area_mm2 for i in members)))

    for i, j, length in model.pairs:
        ci, cj = comp_of[i], comp_of[j]
        if ci == cj:
            continue
        for a, b in ((ci, cj), (cj, ci)):
            slot = comps[a].neighbours.setdefault(b, [0.0, 0])
            slot[0] += length
            slot[1] += 1
    return comps, comp_of


def fragmentation_score(total_components: int, distinct_colors: int) -> float:
    """0 (one island per color) .. 100 (shattered).

    Saturating function of *excess* islands — components beyond the ideal of
    one per color — because each excess island costs at least one extra tool
    visit.  25 excess islands ≈ 63, 75 ≈ 95.  It is a heuristic index for
    comparing revisions of a model, not a physical quantity.
    """
    excess = max(0, total_components - max(1, distinct_colors))
    return round(100.0 * (1.0 - math.exp(-excess / 25.0)), 1)


def is_tiny(comp: Component, max_triangles: int, max_area: float) -> bool:
    """A component is a micro-island only if BOTH limits hold, so a few huge
    facets or a dense-but-large patch are never merged away."""
    return comp.tri_count <= max_triangles and comp.area_mm2 <= max_area


def audit_model(model: Model, color_keys: list[str] | None = None,
                max_triangles: int = DEFAULT_MAX_TRIANGLES,
                max_area: float = DEFAULT_MAX_AREA) -> dict:
    if color_keys is None:
        color_keys = [model.color_key(t) for t in model.triangles]
    comps, _comp_of = compute_components(model, color_keys)

    # Per-color rollup.
    colors: dict[str, dict] = {}
    for idx, tri in enumerate(model.triangles):
        key = color_keys[idx]
        slot = colors.setdefault(key, {
            "color": key, "hex": key if key.startswith("#") else None,
            "names": set(), "pid_pindex": set(),
            "triangles": 0, "area_mm2": 0.0,
            "components": 0, "largest_component_triangles": 0,
            "tiny_components": 0})
        slot["triangles"] += 1
        slot["area_mm2"] += tri.area_mm2
        if tri.pid is not None and tri.pindex is not None:
            slot["pid_pindex"].add(f"{tri.pid}:{tri.pindex}")
            entry = model.color_of(tri.pid, tri.pindex)
            if entry is not None and entry.name:
                slot["names"].add(entry.name)

    largest_by_color: dict[str, int] = {}
    for comp in comps:
        slot = colors[comp.color_key]
        slot["components"] += 1
        slot["largest_component_triangles"] = max(
            slot["largest_component_triangles"], comp.tri_count)
        largest_by_color[comp.color_key] = max(
            largest_by_color.get(comp.color_key, 0), comp.tri_count)
        if is_tiny(comp, max_triangles, max_area):
            slot["tiny_components"] += 1

    boundary_edges = 0
    boundary_length = 0.0
    for i, j, length in model.pairs:
        if color_keys[i] != color_keys[j]:
            boundary_edges += 1
            boundary_length += length

    tiny = [c for c in comps if is_tiny(c, max_triangles, max_area)]
    tiny.sort(key=lambda c: (c.tri_count, c.area_mm2))
    distinct = len([k for k in colors if k != UNCOLORED]) or len(colors)

    color_list = []
    for slot in sorted(colors.values(), key=lambda s: -s["triangles"]):
        color_list.append({
            "color": slot["color"], "hex": slot["hex"],
            "names": sorted(slot["names"]),
            "pid_pindex": sorted(slot["pid_pindex"]),
            "triangles": slot["triangles"],
            "area_mm2": round(slot["area_mm2"], 2),
            "components": slot["components"],
            "largest_component_triangles":
                slot["largest_component_triangles"],
            "tiny_components": slot["tiny_components"]})

    return {
        "file": model.path,
        "unit": model.unit,
        "objects": len(model.objects),
        "triangles": len(model.triangles),
        "total_area_mm2": round(sum(t.area_mm2 for t in model.triangles), 2),
        "distinct_colors": distinct,
        "uncolored_triangles": colors.get(UNCOLORED, {}).get("triangles", 0),
        "paint_color_triangles": model.paint_count,
        "components": len(comps),
        "excess_components": max(0, len(comps) - max(1, distinct)),
        "estimated_extra_tool_visits": max(0, len(comps) - max(1, distinct)),
        "fragmentation_score": fragmentation_score(len(comps), distinct),
        "boundary_edges": boundary_edges,
        "boundary_length_mm": round(boundary_length, 2),
        "open_edges": model.open_edges,
        "nonmanifold_edges": model.nonmanifold_edges,
        "tiny_thresholds": {"max_triangles": max_triangles,
                            "max_area_mm2": max_area},
        "tiny_components": len(tiny),
        "tiny_triangles": sum(c.tri_count for c in tiny),
        "tiny_area_mm2": round(sum(c.area_mm2 for c in tiny), 2),
        "colors": color_list,
        "tiny_component_list": [
            {"component": c.comp_id, "color": c.color_key,
             "triangles": c.tri_count, "area_mm2": round(c.area_mm2, 3),
             "neighbour_colors": sorted({comps[n].color_key
                                         for n in c.neighbours})}
            for c in tiny[:50]],
        "warnings": list(model.warnings),
    }


def format_audit_text(audit: dict) -> str:
    lines = []
    lines.append(f"ChromaBudget audit — {audit['file']}")
    lines.append(
        f"  triangles {audit['triangles']:,}   objects {audit['objects']}   "
        f"surface {audit['total_area_mm2']:,.1f} mm²   unit {audit['unit']}")
    lines.append(
        f"  colors {audit['distinct_colors']}   "
        f"components {audit['components']}   "
        f"excess islands {audit['excess_components']}   "
        f"fragmentation score {audit['fragmentation_score']:.1f}/100")
    lines.append(
        f"  color-boundary edges {audit['boundary_edges']:,} "
        f"({audit['boundary_length_mm']:,.1f} mm of shared border)")
    th = audit["tiny_thresholds"]
    lines.append(
        f"  micro-islands (≤{th['max_triangles']} tris AND "
        f"≤{th['max_area_mm2']:g} mm²): {audit['tiny_components']} "
        f"({audit['tiny_triangles']} tris, {audit['tiny_area_mm2']:.1f} mm²)")
    lines.append("")
    lines.append(f"  {'color':<12} {'tris':>8} {'area mm²':>10} "
                 f"{'islands':>8} {'largest':>8} {'tiny':>6}")
    for c in audit["colors"]:
        label = c["hex"] or c["color"]
        if c["names"]:
            label += f" ({', '.join(c['names'])})"
        lines.append(f"  {label:<12} {c['triangles']:>8,} "
                     f"{c['area_mm2']:>10,.1f} {c['components']:>8} "
                     f"{c['largest_component_triangles']:>8,} "
                     f"{c['tiny_components']:>6}")
    if audit["tiny_component_list"]:
        lines.append("")
        lines.append("  smallest micro-islands:")
        for t in audit["tiny_component_list"][:10]:
            lines.append(
                f"    #{t['component']} {t['color']} — {t['triangles']} tris, "
                f"{t['area_mm2']:.2f} mm², neighbours: "
                f"{', '.join(t['neighbour_colors']) or 'none'}")
    for warning in audit["warnings"]:
        lines.append(f"  WARNING: {warning}")
    return "\n".join(lines)


# --------------------------------------------------------------------------
# Cleaning
# --------------------------------------------------------------------------

@dataclass
class CleanResult:
    color_keys: list[str]
    assignments: dict[int, tuple[str | None, int | None]]  # tri -> (pid, pindex)
    rounds: int
    reassigned_triangles: int
    merged_components: int
    before: dict
    after: dict


def clean_colors(model: Model, max_triangles: int, max_area: float,
                 max_rounds: int = DEFAULT_MAX_ROUNDS,
                 allow_eliminate_color: bool = False) -> CleanResult:
    """Merge micro-islands into the neighbour sharing the longest boundary.

    Each round reassigns a set of mutually non-adjacent tiny components
    (smallest first), then recomputes components — merging one island can
    grow or connect its neighbours, so decisions are never made on stale
    topology for adjacent islands.
    """
    color_keys = [model.color_key(t) for t in model.triangles]
    # Representative (pid, pindex) per triangle, updated as colors change.
    rep: list[tuple[str | None, int | None]] = [
        (t.pid, t.pindex) for t in model.triangles]
    before = audit_model(model, color_keys, max_triangles, max_area)

    merged = 0
    reassigned = 0
    rounds = 0
    for _ in range(max_rounds):
        comps, _ = compute_components(model, color_keys)
        largest_by_color: dict[str, int] = {}
        for comp in comps:
            largest_by_color[comp.color_key] = max(
                largest_by_color.get(comp.color_key, 0), comp.tri_count)

        qualifying = []
        for comp in comps:
            if comp.color_key == UNCOLORED:
                continue                      # never invent a color
            if not is_tiny(comp, max_triangles, max_area):
                continue
            if (not allow_eliminate_color
                    and comp.tri_count >= largest_by_color[comp.color_key]):
                continue                      # protect each color's main body
            # Must touch a different color to merge into.
            if not any(comps[n].color_key != comp.color_key
                       for n in comp.neighbours):
                continue
            qualifying.append(comp)
        if not qualifying:
            break
        qualifying.sort(key=lambda c: (c.tri_count, c.area_mm2, c.comp_id))

        # Greedy independent set: skip islands adjacent to one already
        # chosen this round; they are reconsidered next round.
        chosen: list[Component] = []
        blocked: set[int] = set()
        for comp in qualifying:
            if comp.comp_id in blocked:
                continue
            chosen.append(comp)
            blocked.add(comp.comp_id)
            blocked.update(comp.neighbours)

        for comp in chosen:
            # Neighbour color with the longest shared boundary (ties:
            # more boundary edges, then larger neighbour, then name).
            by_color: dict[str, list] = {}
            for n_id, (length, edges) in comp.neighbours.items():
                ncomp = comps[n_id]
                if ncomp.color_key == comp.color_key:
                    continue
                slot = by_color.setdefault(ncomp.color_key, [0.0, 0, 0, ncomp])
                slot[0] += length
                slot[1] += edges
                slot[2] = max(slot[2], ncomp.tri_count)
                if ncomp.tri_count > slot[3].tri_count:
                    slot[3] = ncomp
            target_key, (_l, _e, _s, target_comp) = max(
                by_color.items(),
                key=lambda kv: (kv[1][0], kv[1][1], kv[1][2], kv[0]))
            # Representative pid/pindex: most common among target triangles.
            target_rep = Counter(rep[i] for i in target_comp.tri_indices
                                 ).most_common(1)[0][0]
            for idx in comp.tri_indices:
                color_keys[idx] = target_key
                rep[idx] = target_rep
            merged += 1
            reassigned += comp.tri_count
        rounds += 1

    after = audit_model(model, color_keys, max_triangles, max_area)
    assignments = {i: rep[i] for i in range(len(model.triangles))
                   if rep[i] != (model.triangles[i].pid,
                                 model.triangles[i].pindex)}
    return CleanResult(color_keys=color_keys, assignments=assignments,
                       rounds=rounds, reassigned_triangles=reassigned,
                       merged_components=merged, before=before, after=after)


_TRIANGLE_TAG_RE = re.compile(r"<(?:[\w.-]+:)?triangle\b[^>]*?/>", re.DOTALL)


def _rewrite_triangle_tag(tag: str, pid: str | None,
                          pindex: int | None) -> str:
    """Set/remove pid & pindex attributes on one <triangle .../> tag string,
    leaving every other attribute (incl. paint_color) untouched."""
    for name, value in (("pid", pid),
                        ("pindex", None if pindex is None else str(pindex))):
        pattern = re.compile(rf'\s{name}\s*=\s*("[^"]*"|\'[^\']*\')')
        if value is None:
            tag = pattern.sub("", tag, count=1)
        elif pattern.search(tag):
            tag = pattern.sub(f' {name}="{value}"', tag, count=1)
        else:
            tag = tag[:-2].rstrip() + f' {name}="{value}"/>'
    return tag


def rewrite_model_xml(xml_bytes: bytes,
                      assignments: dict[int, tuple[str | None, int | None]],
                      expected_triangles: int) -> bytes:
    """Surgically rewrite pid/pindex on changed <triangle> tags only.

    Working on the original text (rather than re-serialising a DOM) keeps
    namespaces, formatting, metadata and every untouched byte of the model
    exactly as the exporting slicer wrote them.
    """
    text = xml_bytes.decode("utf-8")
    tags = list(_TRIANGLE_TAG_RE.finditer(text))
    if len(tags) != expected_triangles:
        raise ChromaBudgetError(
            f"model XML has {len(tags)} self-closing <triangle/> tags but "
            f"{expected_triangles} parsed triangles; refusing to guess — "
            "please report this file shape")
    if not assignments:
        return xml_bytes
    out: list[str] = []
    pos = 0
    for idx, match in enumerate(tags):
        out.append(text[pos:match.start()])
        tag = match.group(0)
        if idx in assignments:
            pid, pindex = assignments[idx]
            tag = _rewrite_triangle_tag(tag, pid, pindex)
        out.append(tag)
        pos = match.end()
    out.append(text[pos:])
    return "".join(out).encode("utf-8")


def write_cleaned_3mf(in_path: str, out_path: str,
                      assignments: dict[int, tuple[str | None, int | None]],
                      expected_triangles: int) -> None:
    """Copy the 3MF, changing only triangle pid/pindex in the model XML.

    Every other zip entry is copied byte-for-byte (content, order,
    compression type and timestamp preserved).
    """
    if os.path.abspath(in_path) == os.path.abspath(out_path):
        raise ChromaBudgetError(
            "output path is the input file — ChromaBudget never overwrites "
            "its input; choose a different output name")
    out_dir = os.path.dirname(os.path.abspath(out_path))
    os.makedirs(out_dir, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(dir=out_dir, suffix=".3mf.tmp")
    os.close(fd)
    try:
        with zipfile.ZipFile(in_path) as zin, \
                zipfile.ZipFile(tmp_path, "w") as zout:
            names = zin.namelist()
            model_name = MODEL_PATH if MODEL_PATH in names else next(
                (n for n in names if n.lower().endswith(".model")), None)
            for info in zin.infolist():
                data = zin.read(info.filename)
                if info.filename == model_name:
                    data = rewrite_model_xml(data, assignments,
                                             expected_triangles)
                new_info = zipfile.ZipInfo(info.filename,
                                           date_time=info.date_time)
                new_info.compress_type = info.compress_type
                new_info.external_attr = info.external_attr
                new_info.internal_attr = info.internal_attr
                new_info.create_system = info.create_system
                zout.writestr(new_info, data)
        os.chmod(tmp_path, 0o644)
        os.replace(tmp_path, out_path)
    except BaseException:
        if os.path.exists(tmp_path):
            os.unlink(tmp_path)
        raise


# --------------------------------------------------------------------------
# HTML report (self-contained, inline SVG)
# --------------------------------------------------------------------------

def _svg_bars(rows: list[tuple[str, float, str]], width: int = 560,
              bar_h: int = 22) -> str:
    """rows: (label, value, fill).  Returns an inline SVG bar chart."""
    if not rows:
        return ""
    max_val = max(v for _l, v, _f in rows) or 1.0
    label_w, value_w = 150, 90
    plot_w = width - label_w - value_w
    height = len(rows) * (bar_h + 6) + 4
    parts = [f'<svg width="{width}" height="{height}" '
             f'viewBox="0 0 {width} {height}" role="img">']
    for i, (label, value, fill) in enumerate(rows):
        y = 2 + i * (bar_h + 6)
        w = max(1.0, plot_w * value / max_val)
        parts.append(
            f'<text x="{label_w - 8}" y="{y + bar_h - 7}" text-anchor="end" '
            f'font-size="12" fill="#333">{html_mod.escape(label)}</text>'
            f'<rect x="{label_w}" y="{y}" width="{w:.1f}" height="{bar_h}" '
            f'rx="3" fill="{fill}"/>'
            f'<text x="{label_w + w + 6:.1f}" y="{y + bar_h - 7}" '
            f'font-size="12" fill="#333">{value:,.0f}</text>')
    parts.append("</svg>")
    return "".join(parts)


def _audit_section(audit: dict, heading: str) -> str:
    rows = [(c["hex"] or c["color"], c["triangles"],
             c["hex"] or "#999999") for c in audit["colors"]]
    comp_rows = [(c["hex"] or c["color"], c["components"],
                  c["hex"] or "#999999") for c in audit["colors"]]
    color_rows = "".join(
        "<tr>"
        f'<td><span class="sw" style="background:{c["hex"] or "#ccc"}">'
        f'</span>{html_mod.escape(c["hex"] or c["color"])}'
        f'{" (" + html_mod.escape(", ".join(c["names"])) + ")" if c["names"] else ""}</td>'
        f'<td>{c["triangles"]:,}</td><td>{c["area_mm2"]:,.1f}</td>'
        f'<td>{c["components"]}</td>'
        f'<td>{c["largest_component_triangles"]:,}</td>'
        f'<td>{c["tiny_components"]}</td></tr>'
        for c in audit["colors"])
    warnings = "".join(f'<p class="warn">⚠ {html_mod.escape(w)}</p>'
                       for w in audit["warnings"])
    return f"""
<section>
<h2>{html_mod.escape(heading)}</h2>
<div class="cards">
  <div class="card"><b>{audit['fragmentation_score']:.1f}</b><span>fragmentation /100</span></div>
  <div class="card"><b>{audit['components']}</b><span>color islands</span></div>
  <div class="card"><b>{audit['excess_components']}</b><span>excess islands</span></div>
  <div class="card"><b>{audit['tiny_components']}</b><span>micro-islands</span></div>
  <div class="card"><b>{audit['boundary_edges']:,}</b><span>boundary edges</span></div>
  <div class="card"><b>{audit['triangles']:,}</b><span>triangles</span></div>
</div>
<h3>Triangles per color</h3>{_svg_bars(rows)}
<h3>Islands per color</h3>{_svg_bars(comp_rows)}
<table><thead><tr><th>color</th><th>triangles</th><th>area mm²</th>
<th>islands</th><th>largest island</th><th>micro</th></tr></thead>
<tbody>{color_rows}</tbody></table>
{warnings}
</section>"""


def render_html(before: dict, after: dict | None = None,
                title: str = "ChromaBudget report") -> str:
    delta = ""
    if after is not None:
        delta = f"""
<section class="delta"><h2>Before → after</h2>
<table><thead><tr><th>metric</th><th>before</th><th>after</th><th>change</th></tr></thead>
<tbody>
<tr><td>color islands</td><td>{before['components']}</td><td>{after['components']}</td>
<td>{after['components'] - before['components']:+d}</td></tr>
<tr><td>micro-islands</td><td>{before['tiny_components']}</td><td>{after['tiny_components']}</td>
<td>{after['tiny_components'] - before['tiny_components']:+d}</td></tr>
<tr><td>boundary edges</td><td>{before['boundary_edges']:,}</td><td>{after['boundary_edges']:,}</td>
<td>{after['boundary_edges'] - before['boundary_edges']:+,}</td></tr>
<tr><td>fragmentation score</td><td>{before['fragmentation_score']:.1f}</td>
<td>{after['fragmentation_score']:.1f}</td>
<td>{after['fragmentation_score'] - before['fragmentation_score']:+.1f}</td></tr>
</tbody></table></section>"""
    return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<title>{html_mod.escape(title)}</title>
<style>
body{{font-family:system-ui,-apple-system,'Segoe UI',sans-serif;margin:2rem auto;
max-width:760px;padding:0 1rem;color:#1c1c1e;background:#fafafa}}
h1{{font-size:1.5rem}} h2{{margin-top:2rem}} h3{{margin:1.2rem 0 .4rem;font-size:1rem}}
.cards{{display:flex;flex-wrap:wrap;gap:.6rem}}
.card{{background:#fff;border:1px solid #e2e2e2;border-radius:10px;
padding:.7rem 1rem;min-width:96px;text-align:center}}
.card b{{display:block;font-size:1.4rem}} .card span{{font-size:.75rem;color:#666}}
table{{border-collapse:collapse;background:#fff;margin-top:.6rem}}
th,td{{border:1px solid #e2e2e2;padding:.35rem .7rem;text-align:right;font-size:.9rem}}
th:first-child,td:first-child{{text-align:left}}
.sw{{display:inline-block;width:12px;height:12px;border-radius:3px;
margin-right:.45rem;border:1px solid #0003;vertical-align:-1px}}
.warn{{background:#fff4e0;border:1px solid #f0c36d;border-radius:8px;padding:.6rem .8rem}}
footer{{color:#888;font-size:.8rem;margin-top:2.5rem}}
</style></head><body>
<h1>{html_mod.escape(title)}</h1>
<p>File: <code>{html_mod.escape(before['file'])}</code> ·
micro-island = ≤{before['tiny_thresholds']['max_triangles']} triangles AND
≤{before['tiny_thresholds']['max_area_mm2']:g} mm²</p>
{_audit_section(before, 'Audit' if after is None else 'Before')}
{_audit_section(after, 'After') if after is not None else ''}
{delta}
<footer>Generated by ChromaBudget {__version__} — fragmentation score is a
heuristic index (saturating function of excess islands), useful for comparing
revisions of a model, not a slicer toolchange count.</footer>
</body></html>
"""


# --------------------------------------------------------------------------
# Demo sample
# --------------------------------------------------------------------------

DEMO_COLORS = ["#E4572E", "#2E86AB", "#F2C14E", "#4C956C"]
DEMO_GRID = 40          # cells per side
DEMO_CELL_MM = 1.6      # 64 x 64 mm plate
DEMO_THICKNESS_MM = 2.0


def demo_grid() -> list[list[int]]:
    """40x40 cell color indices: 4 large regions + deliberate speckles."""
    n = DEMO_GRID
    grid = [[0] * n for _ in range(n)]
    for gy in range(n):
        for gx in range(n):
            x, y = (gx + 0.5) / n, (gy + 0.5) / n
            color = 0
            if math.hypot(x - 0.38, y - 0.58) < 0.26:
                color = 1
            if abs(x - y + 0.18) < 0.065:
                color = 2
            if x > 0.76 and y < 0.24:
                color = 3
            grid[gy][gx] = color

    protected: set[tuple[int, int]] = set()

    def paint_block(gx: int, gy: int, w: int, h: int, color: int) -> None:
        for dy in range(h):
            for dx in range(w):
                grid[gy + dy][gx + dx] = color
                protected.add((gx + dx, gy + dy))

    # A few multi-cell islands (dominoes clean up at default thresholds;
    # the 2x2 blocks, at 10.2 mm², deliberately survive them).
    paint_block(6, 30, 2, 1, 3)
    paint_block(30, 33, 1, 2, 1)
    paint_block(12, 6, 2, 1, 2)
    paint_block(33, 18, 2, 2, 0)
    paint_block(4, 14, 2, 2, 2)
    paint_block(20, 36, 2, 2, 3)

    rng = random.Random(42)
    placed = 0
    attempts = 0
    while placed < 34 and attempts < 4000:
        attempts += 1
        gx, gy = rng.randrange(1, n - 1), rng.randrange(1, n - 1)
        if (gx, gy) in protected:
            continue
        color = rng.randrange(4)
        if color == grid[gy][gx]:
            continue
        # Guarantee isolation: no orthogonal neighbour already has `color`.
        if any(grid[gy + dy][gx + dx] == color
               for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1))):
            continue
        grid[gy][gx] = color
        protected.add((gx, gy))
        placed += 1
    return grid


def build_demo_3mf_bytes() -> bytes:
    """A 64x64x2 mm plate: colored top grid, plain sides/bottom, speckles."""
    grid = demo_grid()
    n, cell, thick = DEMO_GRID, DEMO_CELL_MM, DEMO_THICKNESS_MM

    vertices: list[tuple[float, float, float]] = []
    # Top grid vertices (z = thickness), row-major.
    for gy in range(n + 1):
        for gx in range(n + 1):
            vertices.append((gx * cell, gy * cell, thick))
    top = lambda gx, gy: gy * (n + 1) + gx  # noqa: E731
    # Bottom perimeter vertices (z = 0), same x/y as top perimeter.
    bottom_index: dict[tuple[int, int], int] = {}
    for gy in range(n + 1):
        for gx in range(n + 1):
            if gx in (0, n) or gy in (0, n):
                bottom_index[(gx, gy)] = len(vertices)
                vertices.append((gx * cell, gy * cell, 0.0))

    triangles: list[tuple[int, int, int, int]] = []  # v1 v2 v3 pindex
    for gy in range(n):
        for gx in range(n):
            c = grid[gy][gx]
            a, b = top(gx, gy), top(gx + 1, gy)
            d, e = top(gx, gy + 1), top(gx + 1, gy + 1)
            triangles.append((a, b, e, c))
            triangles.append((a, e, d, c))
    # Side walls (color 0), outward winding.
    perimeter = ([(gx, 0) for gx in range(n + 1)]
                 + [(n, gy) for gy in range(1, n + 1)]
                 + [(gx, n) for gx in range(n - 1, -1, -1)]
                 + [(0, gy) for gy in range(n - 1, 0, -1)])
    for (gx1, gy1), (gx2, gy2) in zip(perimeter, perimeter[1:] + perimeter[:1]):
        t1, t2 = top(gx1, gy1), top(gx2, gy2)
        b1, b2 = bottom_index[(gx1, gy1)], bottom_index[(gx2, gy2)]
        triangles.append((t1, b1, b2, 0))
        triangles.append((t1, b2, t2, 0))
    # Bottom face: two large triangles (color 0).
    c00, cn0 = bottom_index[(0, 0)], bottom_index[(n, 0)]
    cnn, c0n = bottom_index[(n, n)], bottom_index[(0, n)]
    triangles.append((c00, cnn, cn0, 0))
    triangles.append((c00, c0n, cnn, 0))

    color_xml = "".join(f'<color color="{c}"/>' for c in DEMO_COLORS)
    vertex_xml = "".join(
        f'<vertex x="{x:.3f}" y="{y:.3f}" z="{z:.3f}"/>'
        for x, y, z in vertices)
    triangle_xml = "".join(
        f'<triangle v1="{a}" v2="{b}" v3="{c}" pid="1" pindex="{p}"/>'
        for a, b, c, p in triangles)
    model_xml = f"""<?xml version="1.0" encoding="UTF-8"?>
<model unit="millimeter" xml:lang="en-US"
  xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02"
  xmlns:m="http://schemas.microsoft.com/3dmanufacturing/material/2015/02">
 <resources>
  <m:colorgroup id="1">{color_xml}</m:colorgroup>
  <object id="2" type="model" pid="1" pindex="0">
   <mesh>
    <vertices>{vertex_xml}</vertices>
    <triangles>{triangle_xml}</triangles>
   </mesh>
  </object>
 </resources>
 <build><item objectid="2"/></build>
</model>
"""
    content_types = """<?xml version="1.0" encoding="UTF-8"?>
<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
 <Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>
 <Default Extension="model" ContentType="application/vnd.ms-package.3dmanufacturing-3dmodel+xml"/>
</Types>
"""
    rels = """<?xml version="1.0" encoding="UTF-8"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
 <Relationship Target="/3D/3dmodel.model" Id="rel0"
  Type="http://schemas.microsoft.com/3dmanufacturing/2013/01/3dmodel"/>
</Relationships>
"""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", content_types)
        zf.writestr("_rels/.rels", rels)
        zf.writestr(MODEL_PATH, model_xml)
    return buf.getvalue()


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------

def _add_threshold_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--max-triangles", type=int,
                        default=DEFAULT_MAX_TRIANGLES,
                        help=f"micro-island triangle limit "
                             f"(default {DEFAULT_MAX_TRIANGLES})")
    parser.add_argument("--max-area", type=float, default=DEFAULT_MAX_AREA,
                        help=f"micro-island area limit in mm² "
                             f"(default {DEFAULT_MAX_AREA:g})")


def cmd_audit(args: argparse.Namespace) -> int:
    model = load_3mf(args.file)
    audit = audit_model(model, max_triangles=args.max_triangles,
                        max_area=args.max_area)
    if args.html:
        with open(args.html, "w", encoding="utf-8") as fh:
            fh.write(render_html(audit,
                                 title=f"ChromaBudget audit — "
                                       f"{os.path.basename(args.file)}"))
        print(f"HTML report: {args.html}", file=sys.stderr)
    if args.json:
        print(json.dumps(audit, indent=2))
    else:
        print(format_audit_text(audit))
    return 0


def cmd_clean(args: argparse.Namespace) -> int:
    if os.path.abspath(args.input) == os.path.abspath(args.output):
        raise ChromaBudgetError(
            "output path is the input file — ChromaBudget never overwrites "
            "its input; choose a different output name")
    model = load_3mf(args.input)
    if model.paint_count and not args.allow_painted:
        raise ChromaBudgetError(
            f"{model.paint_count} triangle(s) carry Orca/Bambu paint_color; "
            "cleaning pid/pindex would not change the painted result in the "
            "slicer. Re-export with per-face materials, or pass "
            "--allow-painted to clean the pid/pindex layer anyway.")
    result = clean_colors(model, args.max_triangles, args.max_area,
                          max_rounds=args.max_rounds,
                          allow_eliminate_color=args.allow_eliminate_color)
    write_cleaned_3mf(args.input, args.output, result.assignments,
                      len(model.triangles))
    summary = {
        "input": args.input, "output": args.output,
        "rounds": result.rounds,
        "merged_components": result.merged_components,
        "reassigned_triangles": result.reassigned_triangles,
        "before": result.before, "after": result.after,
    }
    if args.html:
        with open(args.html, "w", encoding="utf-8") as fh:
            fh.write(render_html(result.before, result.after,
                                 title="ChromaBudget clean — "
                                       f"{os.path.basename(args.input)}"))
        print(f"HTML report: {args.html}", file=sys.stderr)
    if args.json:
        print(json.dumps(summary, indent=2))
    else:
        b, a = result.before, result.after
        print(f"ChromaBudget clean — {args.input} → {args.output}")
        print(f"  merged {result.merged_components} micro-island(s) "
              f"({result.reassigned_triangles} triangles) "
              f"in {result.rounds} round(s)")
        print(f"  islands {b['components']} → {a['components']}   "
              f"micro-islands {b['tiny_components']} → {a['tiny_components']}   "
              f"boundary edges {b['boundary_edges']:,} → "
              f"{a['boundary_edges']:,}")
        print(f"  fragmentation {b['fragmentation_score']:.1f} → "
              f"{a['fragmentation_score']:.1f}/100")
        for warning in b["warnings"]:
            print(f"  WARNING: {warning}")
    return 0


def cmd_demo(args: argparse.Namespace) -> int:
    out = args.output or "chromabudget-demo.3mf"
    with open(out, "wb") as fh:
        fh.write(build_demo_3mf_bytes())
    model = load_3mf(out)
    audit = audit_model(model)
    print(f"Demo sample written: {out}")
    print(format_audit_text(audit))
    print(f"\nTry:  chromabudget.py clean {out} cleaned.3mf "
          f"--max-triangles {DEFAULT_MAX_TRIANGLES} "
          f"--max-area {DEFAULT_MAX_AREA:g}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="chromabudget",
        description="Audit and clean color fragmentation (micro-islands) "
                    "in multi-color 3MF files.")
    parser.add_argument("--version", action="version",
                        version=f"chromabudget {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    p_audit = sub.add_parser("audit", help="report fragmentation of a 3MF")
    p_audit.add_argument("file")
    p_audit.add_argument("--json", action="store_true",
                         help="print machine-readable JSON")
    p_audit.add_argument("--html", metavar="REPORT.html",
                         help="also write a self-contained HTML report")
    _add_threshold_args(p_audit)
    p_audit.set_defaults(func=cmd_audit)

    p_clean = sub.add_parser(
        "clean", help="merge micro-islands into neighbouring colors")
    p_clean.add_argument("input")
    p_clean.add_argument("output")
    _add_threshold_args(p_clean)
    p_clean.add_argument("--max-rounds", type=int, default=DEFAULT_MAX_ROUNDS,
                         help=f"merge rounds (default {DEFAULT_MAX_ROUNDS})")
    p_clean.add_argument("--allow-eliminate-color", action="store_true",
                         help="allow merging a color's largest/only island "
                              "(can remove a color entirely)")
    p_clean.add_argument("--allow-painted", action="store_true",
                         help="clean pid/pindex even if paint_color is "
                              "present (slicer painting unchanged)")
    p_clean.add_argument("--json", action="store_true",
                         help="print machine-readable JSON summary")
    p_clean.add_argument("--html", metavar="REPORT.html",
                         help="also write a before/after HTML report")
    p_clean.set_defaults(func=cmd_clean)

    p_demo = sub.add_parser("demo", help="generate the sample 3MF")
    p_demo.add_argument("output", nargs="?", default=None,
                        help="output path (default chromabudget-demo.3mf)")
    p_demo.set_defaults(func=cmd_demo)

    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except ChromaBudgetError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
