"""A left-turner giving way to oncoming traffic.

This is the one pairing where the edge the car must not cross is the centre
divider it has been driving beside all the way up the approach, instead of
something lying across its path. Two things used to go wrong there, and both
are pinned here.
"""
import math
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from yield_pipeline.config import DEFAULT_CONFIG as C
from yield_pipeline.model import Movement, TurnType
from yield_pipeline import geometry as geo
from yield_pipeline.placement import (crossbar, crossing, plan_geometry,
                                       segment_clears,
                                       stop_object)


def _crossroads(lane_w=3.5, radius=None):
    """N-S road, road_id 27.  Borders at -lane_w (100), 0 (200), +lane_w (300).

    Ego 27/20012 comes up from the south at x=+lane_w/2 and turns left to the
    west.  Oncoming 27/10012 comes down from the north at x=-lane_w/2.
    """
    h = lane_w / 2.0
    r = radius if radius is not None else 5.0 + h
    cx, cy = h - r, -5.0
    ego = ([(h, float(y)) for y in range(-40, int(cy) + 1)]
           + [(cx + r * math.cos(math.radians(a)), cy + r * math.sin(math.radians(a)))
              for a in [i * 90.0 / 48 for i in range(49)]]
           + [(float(x), cy + r) for x in range(int(cx) - 1, -41, -1)])
    onc = [(-h, float(y)) for y in range(40, -41, -1)]
    records = [{"attributes": {"lane_type": "road", "road_id": "27", "way_id": w},
                "geometry": [(x, float(y)) for y in range(40, -41, -1)]}
               for w, x in (("100", -lane_w), ("200", 0.0), ("300", lane_w))]
    return (Movement("ego", "27", "20012", ego, "S", "W", TurnType.LEFT),
            Movement("onc", "27", "10012", onc, "N", "S", TurnType.STRAIGHT),
            records)


def _mid(line):
    return ((line[0][0] + line[1][0]) / 2.0, (line[0][1] + line[1][1]) / 2.0)


def _inside_oncoming_lane(line, lane_w):
    """Any part of the 2.5 m bar lying in the strip between x=-lane_w and 0."""
    return [p for p in geo.densify(list(line), 0.05) if -lane_w < p[0] < 0.0]


def test_the_bar_never_lies_inside_the_lane_being_yielded_to():
    """The whole point of the wait line. Checked over the 2.5 m, not at the
    two end nodes: a bar meeting the divider at a shallow angle can have both
    ends clear and its middle inside the lane."""
    for lane_w in (2.9, 3.2, 3.5, 4.0, 5.0, 5.74):
        for radius in (None, 5.0, 8.0, 12.0, 20.0):
            ego, onc, records = _crossroads(lane_w, radius)
            line, note = plan_geometry(ego, [onc], records, C)
            assert line is not None, note
            intruding = _inside_oncoming_lane(line, lane_w)
            assert not intruding, (
                f"lane {lane_w} m, radius {radius}: {len(intruding)} points of "
                f"the bar are inside the oncoming lane - {note}")


def test_the_bar_is_placed_backwards_from_the_conflict_never_past_it():
    for lane_w in (2.9, 3.5, 5.0):
        for radius in (None, 8.0, 20.0):
            ego, onc, records = _crossroads(lane_w, radius)
            obstacle, _, exact = stop_object(onc, ego.geometry, records, C)
            s_cross, _, exact = crossing(ego.geometry, obstacle)
            assert exact, "the left turn must really cross the divider"
            line, note = plan_geometry(ego, [onc], records, C)
            assert line is not None, note
            setback = s_cross - geo.distance_along(ego.geometry, _mid(line))
            assert setback > 0.0, f"placed past the conflict - {note}"
            assert setback < C.wait_lines.search_back, (
                f"pushed {setback:.1f} m back, further than the search allows "
                f"- {note}")


def test_the_bar_is_square_to_the_lane_and_the_right_length():
    ego, onc, records = _crossroads()
    line, note = plan_geometry(ego, [onc], records, C)
    assert line is not None, note
    assert abs(geo.distance(line[0], line[1]) - C.wait_lines.width) < 1e-6
    mid = _mid(line)
    s = geo.distance_along(ego.geometry, mid)
    bar = geo.bearing(line[0], line[1])
    lane = geo.bearing(geo.point_at_distance(ego.geometry, max(0.0, s - 1.0)),
                       geo.point_at_distance(ego.geometry, s + 1.0))
    off = abs(abs(geo.normalise_angle(bar - lane)) - 90.0)
    assert off < 2.0, f"{off:.1f} deg off square to the lane"


def test_it_stops_as_close_to_the_conflict_as_it_safely_can():
    """Backwards, but not further than it has to be: one step forward of the
    chosen spot must put the bar inside the lane."""
    lane_w = 3.5
    ego, onc, records = _crossroads(lane_w)
    obstacle, _, _ = stop_object(onc, ego.geometry, records, C)
    s_cross, _, _ = crossing(ego.geometry, obstacle)
    line, note = plan_geometry(ego, [onc], records, C)
    s = geo.distance_along(ego.geometry, _mid(line))
    assert not _inside_oncoming_lane(line, lane_w), note
    a, b = crossbar(ego.geometry, s + C.wait_lines.slide_step, C.wait_lines.width)
    _, gap = segment_clears(a, b, obstacle)
    assert (_inside_oncoming_lane([a, b], lane_w)
            or gap < C.wait_lines.clearance_min), (
        "the bar could have sat closer to the conflict and still been both "
        "out of the lane and 30 cm clear")


def test_the_note_names_the_border_it_actually_stopped_at():
    """It used to print the lane's lower border whichever edge it used."""
    ego, onc, records = _crossroads()
    obstacle, _, how = stop_object(onc, ego.geometry, records, C)
    x = sum(p[0] for p in obstacle) / len(obstacle)
    assert abs(x) < 0.01, "the near edge of the oncoming lane is border 200"
    assert how == "border 200", how


def test_a_crossing_really_met_beats_one_merely_passed_at_a_distance():
    """Nearest approach is not a distance along the road.

    A border the car never touches can have its closest point early on the
    lane; that used to win the ordering and the bar was placed in front of
    something the car never meets.
    """
    ego = Movement("ego", "25", "20012", [(0.0, 0.0), (0.0, 40.0)],
                   "S", "N", TurnType.STRAIGHT)
    met = Movement("met", "27", "20212", [(-20.0, 25.0), (20.0, 25.0)],
                   "W", "E", TurnType.STRAIGHT)
    far = Movement("far", "29", "20212", [(-60.0, 2.0), (-40.0, 2.0)],
                   "W", "E", TurnType.STRAIGHT)
    records = [
        {"attributes": {"lane_type": "road", "road_id": "27", "way_id": "202"},
         "geometry": [(-20.0, 23.25), (20.0, 23.25)]},
        {"attributes": {"lane_type": "road", "road_id": "27", "way_id": "300"},
         "geometry": [(-20.0, 26.75), (20.0, 26.75)]},
        {"attributes": {"lane_type": "road", "road_id": "29", "way_id": "202"},
         "geometry": [(-60.0, 0.25), (-40.0, 0.25)]},
        {"attributes": {"lane_type": "road", "road_id": "29", "way_id": "300"},
         "geometry": [(-60.0, 3.75), (-40.0, 3.75)]},
    ]
    line, note = plan_geometry(ego, [far, met], records, C)
    assert line is not None, note
    assert "27/20212" in note, note
    assert 22.0 < _mid(line)[1] < 23.25, f"line should stop at y=23.25: {note}"
