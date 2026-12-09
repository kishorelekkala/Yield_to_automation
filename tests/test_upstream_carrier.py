"""When the intersection lanelet is too short to hold a wait line, the line
goes on the approach lane that feeds it (the 4012/10012 case in Berlin)."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from yield_pipeline.config import DEFAULT_CONFIG as C
from yield_pipeline.model import Movement, TurnType
from yield_pipeline import geometry as geo
from yield_pipeline.placement import plan_geometry, upstream_lane

S = C.schema


def _scene(lanelet_len):
    """Ego runs north. The lane it gives way to crosses 1 m into the lanelet,
    so a 2.5 m bar cannot fit inside the lanelet at all."""
    ego = Movement("ego", "4012", "10012",
                   [(0.0, 0.0), (0.0, lanelet_len)], "S", "E", TurnType.LEFT)
    crossed = Movement("x", "4037", "30012",
                       [(-20.0, 1.0), (20.0, 1.0)], "W", "E", TurnType.STRAIGHT)
    borders = [
        {"attributes": {S.lane_type: "road", S.road_id: "4037", S.way_id: "300"},
         "geometry": [(-20.0, -0.75), (20.0, -0.75)]},
        {"attributes": {S.lane_type: "road", S.road_id: "4037", S.way_id: "700"},
         "geometry": [(-20.0, 2.75), (20.0, 2.75)]},
    ]
    feeder = {"attributes": {S.lane_type: S.centerline_value,
                             S.lane_morphology: "road",
                             S.road_id: "4059", S.way_id: "10012",
                             S.traffic_rule: None, "fid": "layer:99"},
              "geometry": [(0.0, -30.0), (0.0, 0.0)]}
    return ego, crossed, borders, feeder


def test_the_feeder_lane_is_found_by_its_end_meeting_this_lane_start():
    ego, _x, _b, feeder = _scene(6.0)
    found = upstream_lane(ego, [feeder], C)
    assert found is not None
    assert found["record"] is feeder
    assert abs(found["length"] - 30.0) < 1e-6
    assert found["geometry"][-1] == (0.0, 0.0), "must run INTO the lanelet"


def test_a_feeder_that_does_not_touch_this_lane_is_not_used():
    ego, _x, _b, feeder = _scene(6.0)
    feeder["geometry"] = [(50.0, -30.0), (50.0, -5.0)]
    assert upstream_lane(ego, [feeder], C) is None


def test_the_line_moves_onto_the_approach_lane_when_there_is_no_room():
    ego, crossed, borders, feeder = _scene(6.0)

    without, note = plan_geometry(ego, [crossed], borders, C)
    assert "BEST EFFORT" in note, f"expected no room on its own: {note}"

    diag = {}
    line, note = plan_geometry(ego, [crossed], borders, C,
                               diagnostic=diag, upstream=[feeder])
    assert line is not None, note
    assert diag.get("placed_on") is feeder, note
    assert "approach lane 4059_10012" in note, note
    mid_y = (line[0][1] + line[1][1]) / 2.0
    assert mid_y < 0.0, f"the bar should sit on the feeder, at y<0: {mid_y}"
    assert mid_y < -0.3, "and clear of the lane it gives way to"
    assert abs(geo.distance(line[0], line[1]) - C.wait_lines.width) < 1e-6


def test_a_lanelet_with_room_still_keeps_its_own_line():
    """Prepending the feeder must not move a line that was already fine."""
    ego = Movement("ego", "4012", "10012", [(0.0, 0.0), (0.0, 40.0)],
                   "S", "N", TurnType.STRAIGHT)
    crossed = Movement("x", "4037", "30012", [(-20.0, 25.0), (20.0, 25.0)],
                       "W", "E", TurnType.STRAIGHT)
    borders = [
        {"attributes": {S.lane_type: "road", S.road_id: "4037", S.way_id: "300"},
         "geometry": [(-20.0, 23.25), (20.0, 23.25)]},
        {"attributes": {S.lane_type: "road", S.road_id: "4037", S.way_id: "700"},
         "geometry": [(-20.0, 26.75), (20.0, 26.75)]},
    ]
    feeder = {"attributes": {S.lane_type: S.centerline_value,
                             S.lane_morphology: "road",
                             S.road_id: "4059", S.way_id: "10012",
                             "fid": "layer:99"},
              "geometry": [(0.0, -30.0), (0.0, 0.0)]}
    alone, _ = plan_geometry(ego, [crossed], borders, C)
    diag = {}
    with_feeder, note = plan_geometry(ego, [crossed], borders, C,
                                      diagnostic=diag, upstream=[feeder])
    assert diag.get("placed_on") is None, note
    for a, b in zip(alone, with_feeder):
        assert geo.distance(a, b) <= C.wait_lines.slide_step + 1e-9
