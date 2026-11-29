"""Routing graph and shortest paths (plan 5.2 and 6.1).

The graph is every edge in a pack, on all layers (streets, paths, steps), in
both directions. On foot, one-way streets are ignored; ``foot=no`` ways never
reach a pack.

**Connectors** (plan 5.2: "streets + paths + short crossing connectors"). A
path that ends near a street or another path without sharing a node with it
(common where a footway is drawn up to the kerb but not joined) would be a dead
end. Every node with only one edge on the path or steps layer is joined to the
nearest node of another way within ``CONNECTOR_M`` (15 m [Tune]), unless the
two are already within two edges of each other. Connectors have negative edge
ids and layer ``connector``.

**Joining at shared vertices.** Packs split streets only at street junctions,
so a footway that meets a street mid-block ends on one of the street edge's
interior vertices. The graph splits any edge at an interior vertex where
another edge ends (coordinates are exact copies of the OSM node's, so they are
compared exactly). Each piece keeps its pack edge in ``pack_id``. A piece's
length is measured; its rise and fall come from the matching part of the
parent's elevation profile.

Node elevation is the first or last value of an edge's elevation profile;
every edge at a node agrees on it, because profiles keep their sampled ends.

:func:`shortest_path` is A* with a pluggable cost per edge direction. The
heuristic is straight-line distance times ``min_factor``. That factor must not
exceed the smallest cost per metre the cost function can return (0.15 for the
plan 6.2 cost), so the search stays admissible.
"""

from __future__ import annotations

import heapq
import math
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterable

from .geo import XY, LatLon, LocalProjection, haversine_m
from .pack import decode_elevation, decode_geometry

CONNECTOR_M = 15.0
NODE_CELL_M = 100.0
SNAP_LAYERS = ("street", "path")  # a route starts on a street or path, not on steps or a connector
SPLIT_MIN_M = 1.0  # a start this close to an edge end uses that end instead of splitting


@dataclass
class GraphEdge:
    id: int  # the pack edge id when unsplit; negative for pieces of split edges and for connectors
    u: int  # node index at the start of the geometry
    v: int  # node index at the end
    length_m: float
    highway: str
    layer: str  # street, path, steps or connector
    street_id: int | None = None
    gain_m: float | None = None  # u -> v; swap for v -> u
    loss_m: float | None = None
    scenery: int = 0
    neighborhood_id: int | None = None
    coords: list[LatLon] = field(default_factory=list, repr=False)
    pack_id: int | None = None  # the pack edge this is (part of); None for connectors
    no_sidewalk: bool = False  # a major road with no sidewalk: never routed on (costs.make_cost)

    def rise(self, forward: bool) -> float | None:
        if self.gain_m is None:
            return None
        return self.gain_m if forward else self.loss_m


@dataclass
class Route:
    nodes: list[int]  # node indices, start to end
    arcs: list[tuple[int, bool]]  # (edge id, forward) in order
    length_m: float
    cost: float


#: ``cost(edge, forward) -> cost of traversing the edge in that direction``
Cost = Callable[[GraphEdge, bool], float]


def length_cost(edge: GraphEdge, forward: bool) -> float:
    return edge.length_m


def _profile_part(profile: list[float], f0: float, f1: float) -> list[float]:
    """The part of an evenly sampled profile between fractions ``f0`` and ``f1`` of the edge."""
    n = len(profile) - 1

    def at(f: float) -> float:
        x = f * n
        i = min(int(x), n - 1) if n else 0
        t = x - i
        return profile[i] if n == 0 else profile[i] + (profile[i + 1] - profile[i]) * t

    inner = [profile[k] for k in range(n + 1) if f0 * n < k < f1 * n]
    return [at(f0), *inner, at(f1)]


def _rise_fall(profile: list[float]) -> tuple[float, float]:
    up = sum(max(0.0, b - a) for a, b in zip(profile, profile[1:]))
    down = sum(max(0.0, a - b) for a, b in zip(profile, profile[1:]))
    return round(up, 1), round(down, 1)


class Graph:
    def __init__(self, node_ids: list[int], coords: list[LatLon], elevation: list[float | None],
                 edges: list[GraphEdge], projection: LocalProjection):
        self.node_ids = node_ids
        self.coords = coords
        self.elevation = elevation
        self.edges = {e.id: e for e in edges}
        self.projection = projection
        self.xy: list[XY] = [projection.to_xy(p) for p in coords]
        self.adj: list[list[tuple[int, int, bool]]] = [[] for _ in node_ids]  # (to, edge id, forward)
        for e in edges:
            self._link(e)
        self._grid: dict[tuple[int, int], list[int]] = {}
        self._edges_by_cell: dict[tuple[int, int], list[int]] | None = None
        for i, (x, y) in enumerate(self.xy):
            self._grid.setdefault(self._cell(x, y), []).append(i)

    def _link(self, e: GraphEdge) -> None:
        self.adj[e.u].append((e.v, e.id, True))
        if e.v != e.u:
            self.adj[e.v].append((e.u, e.id, False))
        else:
            self.adj[e.u].append((e.u, e.id, False))  # a loop can be run either way round

    @staticmethod
    def _cell(x: float, y: float) -> tuple[int, int]:
        return math.floor(x / NODE_CELL_M), math.floor(y / NODE_CELL_M)

    # --- loading ------------------------------------------------------------------

    @classmethod
    def from_pack(cls, path: str | Path, *, connectors: bool = True) -> "Graph":
        con = sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True)
        try:
            meta = dict(con.execute("SELECT key, value FROM meta"))
            rows = con.execute(
                "SELECT id, street_id, from_node, to_node, highway, length_m, layer, geometry, elevation, "
                "gain_m, loss_m, scenery, neighborhood_id, no_sidewalk FROM edges ORDER BY id"
            ).fetchall()
        finally:
            con.close()
        decoded = [
            (eid, sid, a, b, hw, length, layer, decode_geometry(blob),
             decode_elevation(ele_blob) if ele_blob else None, gain, loss, scenery or 0, hood, no_sw)
            for eid, sid, a, b, hw, length, layer, blob, ele_blob, gain, loss, scenery, hood, no_sw in rows
        ]
        return cls.from_rows((float(meta["origin_lat"]), float(meta["origin_lon"])), decoded, connectors=connectors)

    @classmethod
    def from_rows(cls, origin: LatLon, rows: Iterable[tuple], *, connectors: bool = True) -> "Graph":
        """Build from decoded pack edge rows, in pack id order.

        Each row: ``(id, street_id, from_node, to_node, highway, length_m, layer,
        geometry, elevation profile or None, gain_m, loss_m, scenery, neighborhood_id,
        no_sidewalk)``.
        The route fixtures store exactly these rows, so the Swift port builds the
        same graph from them.
        """
        proj = LocalProjection(*origin)
        index: dict[int, int] = {}
        node_ids: list[int] = []
        coords: list[LatLon] = []
        elevation: list[float | None] = []
        edges: list[GraphEdge] = []

        def node(osm_id: int, at: LatLon, ele: float | None) -> int:
            i = index.get(osm_id)
            if i is None:
                i = index[osm_id] = len(node_ids)
                node_ids.append(osm_id)
                coords.append(at)
                elevation.append(ele)
            elif elevation[i] is None and ele is not None:
                elevation[i] = ele
            return i

        decoded = [(*r[:7], [tuple(p) for p in r[7]], *r[8:]) for r in rows]  # points as tuples
        ends: dict[LatLon, int] = {}  # end coordinate -> pack node id
        for _, _, a, b, _, _, _, geom, *_ in decoded:
            ends.setdefault(geom[0], a)
            ends.setdefault(geom[-1], b)

        next_piece = -1
        for eid, sid, a, b, hw, length, layer, geom, profile, gain, loss, scenery, hood, no_sw in decoded:
            no_sw = bool(no_sw)
            cuts = [k for k in range(1, len(geom) - 1) if geom[k] in ends]
            if not cuts:
                u = node(a, geom[0], profile[0] if profile else None)
                v = node(b, geom[-1], profile[-1] if profile else None)
                edges.append(GraphEdge(eid, u, v, length, hw, layer, sid, gain, loss, scenery, hood, geom, eid, no_sw))
                continue
            seg = [haversine_m(p, q) for p, q in zip(geom, geom[1:])]
            total = sum(seg) or 1.0
            at = [0.0]
            for d in seg:
                at.append(at[-1] + d)
            bounds = [0, *cuts, len(geom) - 1]
            for k0, k1 in zip(bounds, bounds[1:]):
                piece = geom[k0 : k1 + 1]
                f0, f1 = at[k0] / total, at[k1] / total
                sub = _profile_part(profile, f0, f1) if profile else None
                pid_a = a if k0 == 0 else ends[geom[k0]]
                pid_b = b if k1 == len(geom) - 1 else ends[geom[k1]]
                u = node(pid_a, piece[0], sub[0] if sub else None)
                v = node(pid_b, piece[-1], sub[-1] if sub else None)
                g_up, g_down = _rise_fall(sub) if sub else (None, None)
                edges.append(GraphEdge(next_piece, u, v, at[k1] - at[k0], hw, layer, sid, g_up, g_down, scenery,
                                       hood, piece, eid, no_sw))
                next_piece -= 1
        graph = cls(node_ids, coords, elevation, edges, proj)
        if connectors:
            graph.add_connectors()
        return graph

    # --- connectors ---------------------------------------------------------------

    def _ways_at(self, i: int) -> set[int]:
        return {eid for _, eid, _ in self.adj[i]}

    def _within_two_edges(self, a: int, b: int) -> bool:
        first = {to for to, _, _ in self.adj[a]}
        return b in first or any(b == to for n in first for to, _, _ in self.adj[n])

    def add_connectors(self, max_m: float = CONNECTOR_M) -> int:
        """Join dead-end path and steps nodes to a nearby node of another way. Returns how many were added."""
        added = 0
        next_id = min([0, *self.edges]) - 1
        for i in range(len(self.node_ids)):
            arcs = self.adj[i]
            if len(arcs) != 1 or self.edges[arcs[0][1]].layer not in ("path", "steps"):
                continue
            own = self._ways_at(i)
            best, best_d = None, max_m
            for j in self.nodes_near(self.xy[i], max_m):
                if j == i or self._ways_at(j) & own:
                    continue
                d = math.dist(self.xy[i], self.xy[j])
                if d <= best_d and not self._within_two_edges(i, j):
                    best, best_d = j, d
            if best is None:
                continue
            length = haversine_m(self.coords[i], self.coords[best])
            if length <= 0:
                continue
            e = GraphEdge(next_id, i, best, length, "connector", "connector",
                          coords=[self.coords[i], self.coords[best]], pack_id=None)
            self.edges[e.id] = e
            self._link(e)
            next_id -= 1
            added += 1
        return added

    # --- queries ------------------------------------------------------------------

    def nodes_near(self, xy: XY, radius_m: float) -> Iterable[int]:
        x, y = xy
        c0, r0 = self._cell(x - radius_m, y - radius_m)
        c1, r1 = self._cell(x + radius_m, y + radius_m)
        for cx in range(c0, c1 + 1):
            for cy in range(r0, r1 + 1):
                yield from self._grid.get((cx, cy), ())

    def nearest_node(self, at: LatLon, max_m: float = 150.0) -> int | None:
        """The closest node within ``max_m`` (plan 6.3: snap the start within 150 m)."""
        xy = self.projection.to_xy(at)
        best = min(((math.dist(xy, self.xy[i]), i) for i in self.nodes_near(xy, max_m)), default=None)
        return best[1] if best and best[0] <= max_m else None

    def _edge_cells(self) -> dict[tuple[int, int], list[int]]:
        """Grid of edge ids by the cells their segments' bounding boxes overlap, built on first use."""
        if self._edges_by_cell is None:
            cells: dict[tuple[int, int], list[int]] = {}
            for e in self.edges.values():
                pts = [self.projection.to_xy(p) for p in e.coords] or [self.xy[e.u], self.xy[e.v]]
                seen: set[tuple[int, int]] = set()
                for (x0, y0), (x1, y1) in zip(pts, pts[1:]):
                    c0, r0 = self._cell(min(x0, x1), min(y0, y1))
                    c1, r1 = self._cell(max(x0, x1), max(y0, y1))
                    seen.update((cx, cy) for cx in range(c0, c1 + 1) for cy in range(r0, r1 + 1))
                for c in seen:
                    cells.setdefault(c, []).append(e.id)
            self._edges_by_cell = cells
        return self._edges_by_cell

    def snap_start(self, at: LatLon, max_m: float = 150.0, layers: tuple[str, ...] = SNAP_LAYERS) -> int | None:
        """The node a route from ``at`` starts at, or None (plan 6.3 step 1).

        The start snaps to the nearest point on a street or path edge within
        ``max_m``, never onto a road routes may not use (``no_sidewalk``). A point inside an edge (more than 1 m from both ends) splits
        the edge there, so the graph gains a node and the route starts where
        the runner is rather than at a junction that may be far along the road.
        Both pieces keep the pack edge id; rise and fall split in proportion.
        """
        p = self.projection.to_xy(at)
        x, y = p
        c0, r0 = self._cell(x - max_m, y - max_m)
        c1, r1 = self._cell(x + max_m, y + max_m)
        grid = self._edge_cells()
        ids = {eid for cx in range(c0, c1 + 1) for cy in range(r0, r1 + 1) for eid in grid.get((cx, cy), ())}
        best: tuple[float, int, int, float] | None = None  # (distance, edge id, segment, t)
        for eid in sorted(ids):
            e = self.edges[eid]
            if e.layer not in layers or e.no_sidewalk or len(e.coords) < 2:
                continue
            pts = [self.projection.to_xy(q) for q in e.coords]
            for k, (a, b) in enumerate(zip(pts, pts[1:])):
                dx, dy = b[0] - a[0], b[1] - a[1]
                seg2 = dx * dx + dy * dy
                t = 0.0 if seg2 == 0 else max(0.0, min(1.0, ((x - a[0]) * dx + (y - a[1]) * dy) / seg2))
                d = math.hypot(x - (a[0] + t * dx), y - (a[1] + t * dy))
                if d <= max_m and (best is None or d < best[0]):
                    best = (d, eid, k, t)
        if best is None:
            return None
        _, eid, k, t = best
        return self._split(self.edges[eid], k, t)

    def _split(self, e: GraphEdge, k: int, t: float) -> int:
        """Split ``e`` at fraction ``t`` of segment ``k``; return the node there (an end if within 1 m)."""
        pts = [self.projection.to_xy(q) for q in e.coords]
        seg = [math.dist(a, b) for a, b in zip(pts, pts[1:])]
        total = sum(seg)
        along = sum(seg[:k]) + t * seg[k]
        if along <= SPLIT_MIN_M:
            return e.u
        if total - along <= SPLIT_MIN_M:
            return e.v
        a, b = e.coords[k], e.coords[k + 1]
        mid: LatLon = (a[0] + (b[0] - a[0]) * t, a[1] + (b[1] - a[1]) * t)
        f = along / total
        eu, ev = self.elevation[e.u], self.elevation[e.v]
        n = len(self.node_ids)
        self.node_ids.append(min([0, *self.node_ids]) - 1)
        self.coords.append(mid)
        self.elevation.append(eu + (ev - eu) * f if eu is not None and ev is not None else None)
        self.xy.append(self.projection.to_xy(mid))
        self.adj.append([])
        self._grid.setdefault(self._cell(*self.xy[n]), []).append(n)

        self.adj[e.u] = [arc for arc in self.adj[e.u] if arc[1] != e.id]
        self.adj[e.v] = [arc for arc in self.adj[e.v] if arc[1] != e.id]
        del self.edges[e.id]
        first_id = min([0, *self.edges]) - 1

        def part(value: float | None, share: float) -> float | None:
            return None if value is None else round(value * share, 1)

        pieces = [
            GraphEdge(first_id, e.u, n, e.length_m * f, e.highway, e.layer, e.street_id, part(e.gain_m, f),
                      part(e.loss_m, f), e.scenery, e.neighborhood_id, [*e.coords[: k + 1], mid], e.pack_id,
                      e.no_sidewalk),
            GraphEdge(first_id - 1, n, e.v, e.length_m * (1 - f), e.highway, e.layer, e.street_id,
                      part(e.gain_m, 1 - f), part(e.loss_m, 1 - f), e.scenery, e.neighborhood_id,
                      [mid, *e.coords[k + 1 :]], e.pack_id, e.no_sidewalk),
        ]
        for piece in pieces:
            self.edges[piece.id] = piece
            self._link(piece)
        self._edges_by_cell = None
        return n

    def components(self) -> list[int]:
        """Sizes of the connected components, largest first."""
        seen = [False] * len(self.node_ids)
        sizes = []
        for s in range(len(self.node_ids)):
            if seen[s]:
                continue
            seen[s], stack, n = True, [s], 0
            while stack:
                a = stack.pop()
                n += 1
                for b, _, _ in self.adj[a]:
                    if not seen[b]:
                        seen[b] = True
                        stack.append(b)
            sizes.append(n)
        return sorted(sizes, reverse=True)

    def shortest_path(self, source: int, target: int, cost: Cost = length_cost, *,
                      min_factor: float = 1.0) -> Route | None:
        """A* from ``source`` to ``target``, or None when they are not connected."""
        tx, ty = self.xy[target]

        def h(i: int) -> float:
            x, y = self.xy[i]
            return math.hypot(x - tx, y - ty) * min_factor

        best = {source: 0.0}
        back: dict[int, tuple[int, int, bool]] = {}
        heap = [(h(source), 0.0, source)]
        done = set()
        while heap:
            _, g, a = heapq.heappop(heap)
            if a in done:
                continue
            if a == target:
                break
            done.add(a)
            for b, eid, fwd in self.adj[a]:
                ng = g + cost(self.edges[eid], fwd)
                if ng < best.get(b, math.inf):
                    best[b] = ng
                    back[b] = (a, eid, fwd)
                    heapq.heappush(heap, (ng + h(b), ng, b))
        if target not in best:
            return None
        nodes, arcs = [target], []
        while nodes[-1] != source:
            a, eid, fwd = back[nodes[-1]]
            arcs.append((eid, fwd))
            nodes.append(a)
        nodes.reverse()
        arcs.reverse()
        return Route(nodes, arcs, sum(self.edges[e].length_m for e, _ in arcs), best[target])
