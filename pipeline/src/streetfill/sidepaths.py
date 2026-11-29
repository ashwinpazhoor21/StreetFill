"""Paths mapped beside a street as their own way (plan 5.2). All numbers are [Tune].

Plan 5.2 leaves sidewalks out of both layers, because a run along a sidewalk is
credited to its street through the distance tolerance. Many paths beside a road
are mapped as plain ``highway=footway`` (or ``cycleway``, ``path``) without
``footway=sidewalk``, often named after the road ("Peet Road Path") or unnamed.
On the path layer they take the credit from the street: the matcher's
path-beside-street rule gives the run to the path, and the road stays
uncovered.

A path-layer way is a **sidepath**, and is left out like a sidewalk, when:

* it is tagged ``is_sidepath=yes``; or
* at least 80% of points sampled every 10 m along it are within 20 m of a
  street segment whose bearing is within 25° of the path's, and the path is
  either unnamed or named after that street (its name contains the street's
  name without the type word: "Peet Rd Path" beside "Peet Road").

``is_sidepath=no`` always keeps a path. A named trail beside a road with a
different name (a lakefront trail beside a drive) stays a trail.
"""

from __future__ import annotations

import math
import re
from collections import Counter
from typing import Iterable

from .geo import XY, LocalProjection, bearing_xy_deg, dist_xy, point_segment_distance, undirected_bearing_diff_deg
from .osm import PATH, STREET, OsmData, Way

SIDEPATH_M = 20.0
SIDEPATH_SHARE = 0.8
SIDEPATH_BEARING_DEG = 25.0
SAMPLE_M = 10.0
CELL_M = 50.0

#: Street type words dropped before comparing a path's name with a street's.
STREET_TYPES = frozenset({
    "road", "rd", "street", "st", "avenue", "ave", "av", "drive", "dr", "boulevard", "blvd", "lane", "ln",
    "way", "court", "ct", "place", "pl", "parkway", "pkwy", "highway", "hwy", "circle", "cir", "terrace",
    "ter", "trail", "expressway", "expy",
})


def _words(name: str) -> list[str]:
    return re.findall(r"[^\W_]+", name.casefold())


def street_base(name: str | None) -> str:
    """A street's name without its type word: "Peet Road" -> "peet"."""
    words = _words(name or "")
    while words and words[-1] in STREET_TYPES:
        words.pop()
    return " ".join(words)


def named_after(path_name: str, street_name: str | None) -> bool:
    base = street_base(street_name)
    return bool(base) and f" {base} " in f" {' '.join(_words(path_name))} "


def _xy_runs(way: Way, data: OsmData, proj: LocalProjection) -> list[list[XY]]:
    runs: list[list[XY]] = [[]]
    for nid in way.node_ids:
        if nid in data.nodes:
            runs[-1].append(proj.to_xy(data.nodes[nid]))
        elif runs[-1]:
            runs.append([])
    return [r for r in runs if len(r) >= 2]


def _cell(xy: XY) -> tuple[int, int]:
    return math.floor(xy[0] / CELL_M), math.floor(xy[1] / CELL_M)


def find_sidepaths(data: OsmData, ways: Iterable[tuple[Way, str]]) -> set[int]:
    """OSM ids of the path-layer ways among ``ways`` that are sidepaths."""
    ways = list(ways)
    paths = [w for w, layer in ways if layer == PATH]
    if not paths or not data.nodes:
        return set()
    lat0 = sum(p[0] for p in data.nodes.values()) / len(data.nodes)
    lon0 = sum(p[1] for p in data.nodes.values()) / len(data.nodes)
    proj = LocalProjection(lat0, lon0)

    # street segments: (a, b, bearing, street name), indexed by the cells their bounding boxes overlap
    segments: list[tuple[XY, XY, float, str | None]] = []
    grid: dict[tuple[int, int], list[int]] = {}
    for w, layer in ways:
        if layer != STREET:
            continue
        name = w.tags.get("name", "").strip() or None
        for run in _xy_runs(w, data, proj):
            for a, b in zip(run, run[1:]):
                if a == b:
                    continue
                k = len(segments)
                segments.append((a, b, bearing_xy_deg(a, b), name))
                (c0, r0), (c1, r1) = _cell((min(a[0], b[0]), min(a[1], b[1]))), _cell((max(a[0], b[0]), max(a[1], b[1])))
                for cx in range(c0, c1 + 1):
                    for cy in range(r0, r1 + 1):
                        grid.setdefault((cx, cy), []).append(k)

    out: set[int] = set()
    for w in paths:
        flag = w.tags.get("is_sidepath")
        if flag == "yes":
            out.add(w.id)
            continue
        if flag == "no":
            continue
        samples = hits = 0
        beside: Counter[str | None] = Counter()
        for run in _xy_runs(w, data, proj):
            for a, b in zip(run, run[1:]):
                seg = dist_xy(a, b)
                if seg == 0:
                    continue
                bearing = bearing_xy_deg(a, b)
                n = max(1, math.ceil(seg / SAMPLE_M))
                for i in range(n):
                    t = (i + 0.5) / n
                    p = (a[0] + (b[0] - a[0]) * t, a[1] + (b[1] - a[1]) * t)
                    samples += 1
                    found, street = _beside(p, bearing, segments, grid)
                    if found:
                        hits += 1
                        beside[street] += 1
        if not samples or hits < SIDEPATH_SHARE * samples:
            continue
        name = w.tags.get("name", "").strip()
        street = beside.most_common(1)[0][0]
        if not name or named_after(name, street):
            out.add(w.id)
    return out


def _beside(p: XY, bearing: float, segments, grid) -> tuple[bool, str | None]:
    """Whether a roughly parallel street segment lies within 20 m, and the nearest one's name."""
    c0, r0 = _cell((p[0] - SIDEPATH_M, p[1] - SIDEPATH_M))
    c1, r1 = _cell((p[0] + SIDEPATH_M, p[1] + SIDEPATH_M))
    best: tuple[float, str | None] | None = None
    for k in {k for cx in range(c0, c1 + 1) for cy in range(r0, r1 + 1) for k in grid.get((cx, cy), ())}:
        a, b, seg_bearing, name = segments[k]
        if undirected_bearing_diff_deg(bearing, seg_bearing) > SIDEPATH_BEARING_DEG:
            continue
        d = point_segment_distance(p, a, b)
        if d <= SIDEPATH_M and (best is None or d < best[0]):
            best = (d, name)
    return (True, best[1]) if best else (False, None)
