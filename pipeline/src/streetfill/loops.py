"""Candidate loops for a target distance (plan 6.3). All numbers are [Tune] for the week-3 spike.

1. **Snap the start** to the nearest point on a street or path within 150 m,
   splitting that edge there when the point is inside it (``Graph.snap_start``).
2. **Radius** for a target distance D: ``r = 1.1 · D / (2π)``.
3. **Waypoints.** For each of K = 24 bearings θ (evenly spaced, plus up to ±5°
   of jitter), W1 sits at distance r on bearing θ and W2 at bearing θ + 60°
   (±15° of jitter).
   **Rewarding nodes.** Each waypoint snaps to the most rewarding node within
   200 m, the nearest on a tie (to 0.01). A node's reward, from the edges that meet
   there: ``n × new share + selected-scenery share + 0.3 × highlights`` within
   75 m (up to three). New means coverage under 50%, as in scoring. With no
   preferences and no highlights every reward is 0, so this is plain nearest
   snapping. Where no node is within 200 m (open land, water, a rural road
   with far-apart junctions) the waypoint takes the nearest node within r/2.
   **Scenery pull.** Targets are the nodes of edges flagged with Waterfront,
   and the nodes nearest the highlights for Beaches (beach), Parks (park) and
   Landmarks (landmark, historic), when that chip is selected. Only targets
   within D/2 of the start count. Of the targets within 30° of a waypoint's
   bearing, the one nearest that waypoint wins and the waypoint moves onto
   it. At most one waypoint per loop moves.
4. **Path.** A* for S → W1 → W2 → S with the 6.2 cost. Edges used by earlier
   legs carry the reuse penalty on later legs, so a loop comes home a
   different way where the streets allow it.
5. **Distance fit.** If the length misses D by more than 5%, r is scaled by
   D ÷ length and the loop is rebuilt, up to 3 times. Once one attempt is
   short and another long, r is interpolated between them instead, so the
   retries close in rather than overshoot back and forth. The closest attempt
   is kept.
6. **Out-and-back** (``shape="out_and_back"``). One waypoint W on each
   bearing, so the run out is about D/2. W is first placed 0.8 × D/2 from the
   start in a straight line, since the streets are longer than the straight
   line; snapping, the pull and the distance fit work as for loops. The return leg W → S carries a reuse penalty of 1.0 instead
   of 2.0, so it takes a parallel street when one costs less than running
   the same street back, and reuses the outbound path otherwise.
7. **Search area.** Edges with both ends farther than D/2 + 0.5 mi (805 m) from
   the start are never used (6.5), which bounds the work on a big city.
   Waypoints are only nodes the start can reach inside that area, so streets
   cut off from it (a gated estate) never break a loop.

A seed fixes the jitter, so the same start, preferences and seed always give
the same candidates. That is what the Swift port's fixtures need (6.5).
"""

from __future__ import annotations

import math
import random
from dataclasses import dataclass, field
from typing import AbstractSet, Callable, Mapping, Sequence

from .costs import MIN_FACTOR, REUSE_PENALTY, Preferences, make_cost
from .geo import LatLon, bearing_diff_deg, bearing_xy_deg
from .route_highlights import HighlightGrid, HighlightPoint
from .routing import Graph, Route
from .scenery import BEACH, HIGHLIGHT, PARK, WATER, WITHIN_M

K = 24
RADIUS_FACTOR = 1.1
W2_OFFSET_DEG = 60.0
W1_JITTER_DEG = 5.0
W2_JITTER_DEG = 15.0
START_SNAP_M = 150.0
WAYPOINT_SNAP_M = 200.0
WAYPOINT_FALLBACK = 0.5  # with no node within 200 m, the nearest within half the radius
FIT_TOLERANCE = 0.05
FIT_RETRIES = 3
AREA_PAD_M = 805.0  # 0.5 mi
RETURN_REUSE_PENALTY = 1.0  # an out-and-back's return leg (6.3 step 8)
TURNAROUND_FACTOR = 0.8  # W starts 0.8 × D/2 away in a straight line; the streets add the rest
SHAPES = ("loop", "out_and_back")
NEW_BELOW = 0.5  # coverage under this counts as new (6.5)
HIGHLIGHT_REWARD = 0.3
HIGHLIGHT_M = WITHIN_M[HIGHLIGHT]
MAX_HIGHLIGHTS = 3
PULL_SECTOR_DEG = 30.0  # half the W1–W2 spacing
PULL_CATEGORIES = {BEACH: ("beach",), PARK: ("park",), HIGHLIGHT: ("landmark", "historic")}


@dataclass
class Candidate:
    bearing_deg: float
    waypoints: list[int]  # node indices: start, W1, W2 (start, W for an out-and-back)
    arcs: list[tuple[int, bool]]  # graph edge id and direction, in order
    length_m: float
    cost: float
    attempts: int
    distance_error: float  # (length − target) ÷ target
    edge_ids: set[int] = field(default_factory=set)
    pulled: int = 0  # which waypoint the scenery pull moved: 1 (W1), 2 (W2) or 0 (none)
    shape: str = "loop"

    def fits(self, tolerance: float = FIT_TOLERANCE) -> bool:
        return abs(self.distance_error) <= tolerance


def _offset(graph: Graph, origin: int, distance_m: float, bearing_deg: float) -> tuple[float, float]:
    x, y = graph.xy[origin]
    t = math.radians(bearing_deg)
    return x + distance_m * math.sin(t), y + distance_m * math.cos(t)


def _nearby(graph: Graph, xy: tuple[float, float], max_m: float, allowed: AbstractSet[int] | None):
    for i in graph.nodes_near(xy, max_m):
        if allowed is not None and i not in allowed:
            continue
        d = math.dist(xy, graph.xy[i])
        if d <= max_m:
            yield d, i


def _snap_xy(graph: Graph, xy: tuple[float, float], max_m: float, allowed: AbstractSet[int] | None,
             reward: Callable[[int], float] | None = None) -> int | None:
    """The most rewarding node within ``max_m`` (the nearest on a tie, or when there is no reward).

    Rewards are compared to 0.01, so tiny differences in edge length do not beat distance.
    """
    best = None
    for d, i in _nearby(graph, xy, max_m, allowed):
        key = (-round(reward(i), 2) if reward else 0.0, d, i)  # rewards within 0.01 are a tie
        if best is None or key < best:
            best = key
    return best[2] if best else None


def _snap_waypoint(graph: Graph, xy: tuple[float, float], r: float, allowed: AbstractSet[int],
                   reward: Callable[[int], float]) -> int | None:
    """6.3 step 4, with a fallback for sparse streets: the most rewarding node within 200 m, or,
    when there is none (open land, water, a rural road with far-apart junctions), the nearest
    node within half the radius."""
    near = _snap_xy(graph, xy, WAYPOINT_SNAP_M, allowed, reward)
    return near if near is not None else _snap_xy(graph, xy, WAYPOINT_FALLBACK * r, allowed)


class NodeRewards:
    """How rewarding a node is as a waypoint (6.3 step 4), computed on demand and cached."""

    def __init__(self, graph: Graph, prefs: Preferences, coverage: Mapping[int, float],
                 highlights: HighlightGrid | None = None) -> None:
        self.graph, self.prefs, self.coverage, self.highlights = graph, prefs, coverage, highlights
        self._cache: dict[int, float] = {}

    def __call__(self, i: int) -> float:
        if i not in self._cache:
            self._cache[i] = self._reward(i)
        return self._cache[i]

    def _reward(self, i: int) -> float:
        total = new = scenic = 0.0
        for _, eid, _ in self.graph.adj[i]:
            e = self.graph.edges[eid]
            total += e.length_m
            if e.layer in ("street", "path") and e.pack_id is not None and self.coverage.get(e.pack_id, 0.0) < NEW_BELOW:
                new += e.length_m
            if e.scenery & self.prefs.scenery:
                scenic += e.length_m
        r = 0.0
        if total > 0:
            r += self.prefs.newness * new / total + scenic / total
        if self.highlights is not None:
            r += HIGHLIGHT_REWARD * min(self.highlights.count_near(self.graph.xy[i], HIGHLIGHT_M), MAX_HIGHLIGHTS)
        return r


def pull_targets(graph: Graph, start: int, distance_m: float, prefs: Preferences,
                 highlights: Sequence[HighlightPoint] = (), allowed: AbstractSet[int] | None = None) -> list[int]:
    """Nodes the scenery pull can move a waypoint onto (6.3 step 5), within D/2 of the start."""
    reach = distance_m / 2
    sxy = graph.xy[start]
    out: set[int] = set()
    if prefs.scenery & WATER:
        for e in graph.edges.values():
            if e.scenery & WATER:
                out.update((e.u, e.v))
    cats = {c for bit, group in PULL_CATEGORIES.items() if prefs.scenery & bit for c in group}
    for h in highlights:
        if h.category in cats:
            n = _snap_xy(graph, h.xy, WAYPOINT_SNAP_M, allowed)
            if n is not None:
                out.add(n)
    return sorted(i for i in out if i != start and (allowed is None or i in allowed)
                  and math.dist(sxy, graph.xy[i]) <= reach)


def _pull(graph: Graph, start: int, targets: Sequence[int], wanted: Sequence[tuple[float, tuple[float, float]]]):
    """(waypoint index, node) for the one waypoint to move, or None.

    ``wanted`` is each waypoint's bearing and its unsnapped position.
    """
    best = None
    sxy = graph.xy[start]
    for t in targets:
        b = bearing_xy_deg(sxy, graph.xy[t])
        for w, (bearing, xy) in enumerate(wanted):
            if bearing_diff_deg(b, bearing) <= PULL_SECTOR_DEG:
                key = (math.dist(xy, graph.xy[t]), w, t)
                if best is None or key < best:
                    best = key
    return (best[1], best[2]) if best else None


def _area(graph: Graph, start: int, radius_m: float) -> set[int]:
    """Nodes within ``radius_m`` of the start that the start can reach without leaving the search area.

    Streets cut off from the start (a gated estate, a fragment at the pack's
    edge) never become waypoints, so no loop is lost to an unreachable one.
    """
    sx, sy = graph.xy[start]
    disk = {i for i in graph.nodes_near((sx, sy), radius_m) if math.dist((sx, sy), graph.xy[i]) <= radius_m}
    seen, stack = {start}, [start]
    while stack:
        a = stack.pop()
        for b, eid, _ in graph.adj[a]:
            # the edge is usable: inside the area (see _loop) and not a road routes avoid
            if b not in seen and (a in disk or b in disk) and not graph.edges[eid].no_sidewalk:
                seen.add(b)
                stack.append(b)
    return disk & seen


def _next_radius(tried: Sequence[tuple[float, float]], distance_m: float) -> float:
    """The radius for the next distance-fit attempt (6.3 step 7).

    Once one attempt has come out short and another long, the radius is
    interpolated between the closest of each, so retries close in on the
    target instead of overshooting back and forth. Until then it scales by
    D ÷ length.
    """
    short = [t for t in tried if t[1] < distance_m]
    long = [t for t in tried if t[1] > distance_m]
    r, length = tried[-1]
    if not short or not long:
        return r * distance_m / length
    (r0, l0), (r1, l1) = max(short, key=lambda t: t[1]), min(long, key=lambda t: t[1])
    return r0 + (distance_m - l0) * (r1 - r0) / (l1 - l0)


def _loop(graph, stops, prefs, coverage, area, reuse_penalty=REUSE_PENALTY) -> tuple[list[tuple[int, bool]], float, float] | None:
    used: set[int] = set()
    arcs: list[tuple[int, bool]] = []
    length = cost_total = 0.0
    for a, b in zip(stops, stops[1:]):
        base = make_cost(prefs, coverage, used, reuse_penalty)

        def cost(edge, forward, base=base):
            if edge.u not in area and edge.v not in area:
                return math.inf  # outside the search area
            return base(edge, forward)

        leg: Route | None = graph.shortest_path(a, b, cost, min_factor=MIN_FACTOR)
        if leg is None or math.isinf(leg.cost):
            return None
        arcs.extend(leg.arcs)
        used.update(e for e, _ in leg.arcs)
        length += leg.length_m
        cost_total += leg.cost
    return arcs, length, cost_total


def generate_candidates(
    graph: Graph,
    start: LatLon,
    distance_m: float,
    prefs: Preferences = Preferences(),
    coverage: Mapping[int, float] = {},
    *,
    highlights: Sequence[HighlightPoint] = (),
    seed: int = 0,
    k: int = K,
    shape: str = "loop",
) -> list[Candidate]:
    """Up to ``k`` candidates around ``start``, one per bearing, the best distance fit for each bearing.

    ``shape`` is ``"loop"`` or ``"out_and_back"``. Raises ``ValueError`` when no
    street or path is within 150 m of the start. The graph may gain a node at
    the start (``Graph.snap_start``).
    """
    if distance_m <= 0:
        raise ValueError("distance must be positive")
    if shape not in SHAPES:
        raise ValueError(f"shape must be one of {SHAPES}")
    loop = shape == "loop"
    s = graph.snap_start(start, START_SNAP_M)
    if s is None:
        raise ValueError("no street or path within 150 m of the start")
    rng = random.Random(seed)
    area = _area(graph, s, distance_m / 2 + AREA_PAD_M)
    reward = NodeRewards(graph, prefs, coverage, HighlightGrid(highlights) if highlights else None)
    targets = pull_targets(graph, s, distance_m, prefs, highlights, area)
    out: list[Candidate] = []
    seen: set[tuple[tuple[int, bool], ...]] = set()
    for j in range(k):
        theta = 360.0 * j / k + rng.uniform(-W1_JITTER_DEG, W1_JITTER_DEG)
        if loop:
            theta2 = theta + W2_OFFSET_DEG + rng.uniform(-W2_JITTER_DEG, W2_JITTER_DEG)
            r = RADIUS_FACTOR * distance_m / (2 * math.pi)
        else:
            r = TURNAROUND_FACTOR * distance_m / 2
        best: Candidate | None = None
        tried: list[tuple[float, float]] = []  # (radius, length) of each attempt
        for attempt in range(1, FIT_RETRIES + 2):  # the first try plus up to 3 retries
            wanted = [(theta % 360, _offset(graph, s, r, theta))]
            if loop:
                wanted.append((theta2 % 360, _offset(graph, s, r, theta2)))
            ws = [_snap_waypoint(graph, xy, r, area, reward) for _, xy in wanted]
            pulled = _pull(graph, s, targets, wanted) if targets else None
            if pulled is not None and pulled[1] in {s, *ws[:pulled[0]], *ws[pulled[0] + 1:]}:
                pulled = None  # the pull would land on the start or the other waypoint
            if pulled is not None:
                ws[pulled[0]] = pulled[1]
            if None in ws or len({s, *ws}) < len(ws) + 1:
                break
            stops = [s, *ws]
            built = _loop(graph, stops + [s], prefs, coverage, area,
                          REUSE_PENALTY if loop else RETURN_REUSE_PENALTY)
            if built is None:
                break
            arcs, length, cost = built
            cand = Candidate(theta % 360, stops, arcs, length, cost, attempt,
                             (length - distance_m) / distance_m, {e for e, _ in arcs},
                             pulled[0] + 1 if pulled else 0, shape)
            if best is None or abs(cand.distance_error) < abs(best.distance_error):
                best = cand
            if cand.fits() or length <= 0:
                break
            tried.append((r, length))
            r = _next_radius(tried, distance_m)
        if best is not None:
            key = tuple(best.arcs)
            if key not in seen:
                seen.add(key)
                out.append(best)
    return out
