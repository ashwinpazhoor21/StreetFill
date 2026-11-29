"""Paths mapped beside a street as their own way (plan 5.2). Synthetic data only."""

import pytest
from test_path_matching import make

from streetfill.sidepaths import named_after, street_base

ROAD = (1, {"highway": "secondary", "name": "Peet Road"}, [(0, 0), (200, 0), (400, 0)])


def kept_paths(*paths):
    net = make([ROAD, *paths])
    return {e.way_id for e in net.edges if e.layer == "path"}, net.sidepaths


def test_street_base_and_names():
    assert street_base("Peet Road") == "peet" and street_base("Mission View Drive") == "mission view"
    assert street_base("Road") == "" and street_base(None) == ""
    assert named_after("Peet Road Path", "Peet Road") and named_after("Peet Rd Path", "Peet Road")
    assert named_after("peet  road   path", "Peet Road")
    assert not named_after("Lakefront Trail", "Lake Shore Drive")
    assert not named_after("Peeter Trail", "Peet Road")  # whole words only
    assert not named_after("Path", "Road")


@pytest.mark.parametrize("tags, offset, sidepath", [
    ({"highway": "footway", "name": "Peet Road Path"}, 12, True),  # named after the road
    ({"highway": "footway"}, 8, True),  # unnamed, beside the road
    ({"highway": "cycleway", "name": "Peet Rd Path"}, 15, True),
    ({"highway": "footway", "name": "Creek Trail"}, 12, False),  # a trail with its own name stays
    ({"highway": "footway"}, 35, False),  # too far from the road
    ({"highway": "footway", "name": "Peet Road Path", "is_sidepath": "no"}, 12, False),
])
def test_paths_beside_the_road(tags, offset, sidepath):
    kept, side = kept_paths((2, tags, [(0, offset), (400, offset)]))
    assert (side == [2]) is sidepath and (2 in kept) is not sidepath


def test_is_sidepath_yes_is_always_a_sidepath():
    _, side = kept_paths((2, {"highway": "footway", "name": "Far Walk", "is_sidepath": "yes"}, [(0, 300), (400, 300)]))
    assert side == [2]


def test_a_path_that_leaves_the_road_stays():
    # beside the road for 100 m, then off across a park for 300 m: well under 80% beside
    kept, side = kept_paths((2, {"highway": "footway"}, [(0, 10), (100, 10), (100, 310)]))
    assert side == [] and kept == {2}


def test_a_crossing_path_is_not_beside_the_road():
    kept, side = kept_paths((2, {"highway": "footway"}, [(200, -100), (200, 100)]))
    assert side == [] and kept == {2}


def test_a_run_on_a_sidepath_credits_the_street():
    from datetime import timedelta

    from test_matcher import PROJ, T0

    from streetfill.health import RoutePoint
    from streetfill.matcher import MatchEdge, Matcher

    net = make([ROAD, (2, {"highway": "footway", "name": "Peet Road Path"}, [(0, 12), (400, 12)])])
    edges = [MatchEdge(e.id, e.street_key, e.highway, e.coords, e.layer) for e in net.edges]
    assert {e.layer for e in edges} == {"street"}
    m = Matcher(edges, PROJ)
    run = [RoutePoint(*PROJ.to_latlon((x, 12)), T0 + timedelta(seconds=x / 3), 5.0) for x in range(0, 401, 3)]
    visited = m.match(run)
    assert len(visited) == len(m.checkpoints)  # every checkpoint on the road
