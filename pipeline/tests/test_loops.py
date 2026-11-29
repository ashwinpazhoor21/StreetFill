"""Candidate loops (plan 6.3). A synthetic street grid only."""

import math
import time

import pytest
from test_path_matching import make
from test_routing_graph import graph_of

from streetfill.costs import Preferences
from streetfill.geo import haversine_m
from streetfill.loops import AREA_PAD_M, generate_candidates
from test_matcher import PROJ


@pytest.fixture(scope="module")
def city(tmp_path_factory):
    # a 4 x 4 km grid of streets 100 m apart; the start is in the middle
    xs = range(-2000, 2001, 100)
    lines = [(i + 1, {"highway": "residential", "name": f"H{i}"}, [(x, y) for x in xs]) for i, y in enumerate(xs)]
    lines += [(1000 + i, {"highway": "residential", "name": f"V{i}"}, [(x, y) for y in xs]) for i, x in enumerate(xs)]
    return graph_of(make(lines), tmp_path_factory.mktemp("loops"))


START = PROJ.to_latlon((10, -5))


def closed(g, cand):
    """The arcs form one continuous walk from the start back to the start."""
    at = cand.waypoints[0]
    for eid, fwd in cand.arcs:
        e = g.edges[eid]
        here, there = (e.u, e.v) if fwd else (e.v, e.u)
        if here != at:
            return False
        at = there
    return at == cand.waypoints[0]


def test_loops_hit_the_distance_and_come_home(city):
    cands = generate_candidates(city, START, 5000, seed=1)
    assert len(cands) >= 20  # one per bearing, minus duplicates
    assert all(closed(city, c) for c in cands)
    fitting = [c for c in cands if c.fits()]
    assert len(fitting) >= 0.8 * len(cands), [round(c.distance_error, 3) for c in cands]
    for c in cands:
        assert c.length_m == pytest.approx(sum(city.edges[e].length_m for e, _ in c.arcs))


def test_loops_avoid_repeating_streets(city):
    for c in generate_candidates(city, START, 5000, seed=2):
        # on an open grid the reuse penalty keeps almost every edge to one pass
        assert len(c.edge_ids) >= 0.9 * len(c.arcs)


def test_waypoints_spread_around_the_start(city):
    cands = generate_candidates(city, START, 5000, seed=3)
    bearings = sorted(c.bearing_deg for c in cands)
    gaps = [b - a for a, b in zip(bearings, bearings[1:])] + [360 - bearings[-1] + bearings[0]]
    assert max(gaps) < 30  # 24 bearings, 15° apart, plus up to ±5° of jitter each


def test_same_seed_same_loops(city):
    a = [c.arcs for c in generate_candidates(city, START, 4000, seed=7)]
    b = [c.arcs for c in generate_candidates(city, START, 4000, seed=7)]
    c = [c.arcs for c in generate_candidates(city, START, 4000, seed=8)]
    assert a == b and a != c


def test_search_stays_near_the_start(city):
    start_node = city.nearest_node(START)
    limit = 3000 / 2 + AREA_PAD_M
    for cand in generate_candidates(city, START, 3000, seed=4):
        for eid, _ in cand.arcs:
            e = city.edges[eid]
            near = min(math.dist(city.xy[start_node], city.xy[n]) for n in (e.u, e.v))
            assert near <= limit + 1


def test_preferences_reach_the_cost(city):
    # every street already fully run: newness only adds a small penalty, but the loops still form
    coverage = {e.pack_id: 1.0 for e in city.edges.values()}
    cands = generate_candidates(city, START, 4000, Preferences(newness=1.0), coverage, seed=5)
    assert cands and all(closed(city, c) for c in cands)


def test_bad_starts_and_distances(city):
    with pytest.raises(ValueError, match="150 m"):
        generate_candidates(city, PROJ.to_latlon((9000, 9000)), 5000)
    with pytest.raises(ValueError, match="positive"):
        generate_candidates(city, START, 0)


def test_generation_is_quick(city):
    t0 = time.perf_counter()
    generate_candidates(city, START, 8000, seed=6)
    assert time.perf_counter() - t0 < 30


def test_start_mid_block_on_a_long_road(tmp_path):
    # a 1.2 x 0.4 km block whose nearest junction is 600 m from the start: snapping used to fail here
    block = make([(1, {"highway": "residential", "name": "Long Road"}, [(0, 0), (1200, 0)]),
                  (2, {"highway": "residential", "name": "East Lane"}, [(1200, 0), (1200, 400)]),
                  (3, {"highway": "residential", "name": "Back Road"}, [(1200, 400), (0, 400)]),
                  (4, {"highway": "residential", "name": "West Lane"}, [(0, 400), (0, 0)])])
    g = graph_of(block, tmp_path)
    start = PROJ.to_latlon((600, -20))
    cands = generate_candidates(g, start, 3200, seed=1)
    assert cands
    for c in cands:
        assert PROJ.to_xy(g.coords[c.waypoints[0]]) == pytest.approx((600, 0), abs=0.5) and closed(g, c)
    assert any(abs(c.length_m - 3200) < 1 for c in cands)  # once round the block, from where the runner stands


def test_next_radius_closes_in_once_bracketed():
    from streetfill.loops import _next_radius

    assert _next_radius([(1000, 4000)], 5000) == pytest.approx(1250)  # short: scale up
    assert _next_radius([(1000, 6000)], 5000) == pytest.approx(1000 * 5000 / 6000)  # long: scale down
    # one short and one long: interpolate between the closest of each, not overshoot again
    assert _next_radius([(1000, 4000), (1300, 6000), (1200, 5500)], 5000) == pytest.approx(1000 + 1000 * 200 / 1500)


def test_waypoints_skip_streets_the_start_cannot_reach(tmp_path):
    # a 1.2 km square of streets, and an island of streets 150 m away that no way joins
    # (mapped as 300 m ways, so there is a node every 300 m and none in the middle)
    corners = [(0, 0), (1200, 0), (1200, 1200), (0, 1200), (0, 0)]
    pts = [(a[0] + (b[0] - a[0]) * k / 4, a[1] + (b[1] - a[1]) * k / 4)
           for a, b in zip(corners, corners[1:]) for k in range(4)] + [(0, 0)]
    lines = [(i + 1, {"highway": "residential", "name": f"Side {i // 4}"}, [p, q])
             for i, (p, q) in enumerate(zip(pts, pts[1:]))]
    lines.append((99, {"highway": "residential", "name": "Island"}, [(1350, 300), (1350, 900)]))
    g = graph_of(make(lines), tmp_path)
    from streetfill.loops import _area

    s = g.snap_start(PROJ.to_latlon((600, 0)))
    area = _area(g, s, 3000)
    island = {i for i in range(len(g.coords)) if PROJ.to_xy(g.coords[i])[0] > 1300}
    assert island and not island & area
    cands = generate_candidates(g, PROJ.to_latlon((600, 0)), 4800, seed=3)
    assert cands and all(not set(c.waypoints) & island for c in cands)
    assert any(c.fits() for c in cands)  # round the square, with waypoints found beyond 200 m
