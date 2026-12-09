"""The wait line goes in front of whatever the car reaches FIRST.

A car stops once. If a cycle crossing comes before the lane it also gives way
to, the line belongs before the cycle crossing. Ordering vehicles ahead of
crossings put the line past the crossing the car met first.

The line must also stay wholly on the near side of that obstacle - the whole
2.5 m of it, not just its two end nodes.
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from yield_pipeline.config import DEFAULT_CONFIG as C
from yield_pipeline.model import Movement, TurnType
from yield_pipeline.placement import plan_geometry, segment_clears, stop_object


def _ego():
    return Movement(feature_id='ego', road_id='25', way_id='20012',
                    geometry=[(0.0, 0.0), (0.0, 40.0)],
                    entry_arm='S', exit_arm='N', turn=TurnType.STRAIGHT)


def _cycle(y=10.0):
    return Movement(feature_id='c', road_id='306', way_id='700',
                    geometry=[(-6.0, y), (6.0, y)],
                    entry_arm='S', exit_arm='S', turn=TurnType.STRAIGHT,
                    is_vru=True)


def _lane(y=20.0):
    return Movement(feature_id='v', road_id='27', way_id='20212',
                    geometry=[(-20.0, y), (20.0, y)],
                    entry_arm='W', exit_arm='E', turn=TurnType.STRAIGHT)


def _borders(y=20.0, half=1.75):
    return [{'attributes': {'lane_type': 'road', 'road_id': '27', 'way_id': '202'},
             'geometry': [(-20.0, y - half), (20.0, y - half)]},
            {'attributes': {'lane_type': 'road', 'road_id': '27', 'way_id': '300'},
             'geometry': [(-20.0, y + half), (20.0, y + half)]}]


def test_nearest_obstacle_wins_even_when_it_is_a_crossing():
    ego, cycle, lane = _ego(), _cycle(10.0), _lane(20.0)
    # Vehicle lane listed FIRST, but the cycle crossing is reached first.
    geom, note = plan_geometry(ego, [lane, cycle], _borders(), C)
    assert geom is not None, note
    assert geom[0][1] < 10.0, f'line must stop before the crossing: {note}'
    assert '306' in note, note


def test_line_never_crosses_what_it_stops_for():
    ego, cycle, lane = _ego(), _cycle(10.0), _lane(20.0)
    records = _borders()
    geom, _ = plan_geometry(ego, [lane, cycle], records, C)
    for target in (cycle, lane):
        obstacle, _, _ = stop_object(target, ego.geometry, records, C)
        crosses, gap = segment_clears(geom[0], geom[-1], obstacle)
        assert not crosses, 'the wait line lies across something it yields to'
        assert gap >= C.wait_lines.clearance_min - 1e-6


def test_clearance_is_measured_from_the_whole_line_not_just_the_ends():
    """An angled obstacle can be nearest to the middle of the line."""
    a, b = (-1.25, 0.0), (1.25, 0.0)
    # A shallow V dipping toward the middle of the line.
    obstacle = [(-3.0, 1.2), (0.0, 0.31), (3.0, 1.2)]
    crosses, gap = segment_clears(a, b, obstacle)
    assert not crosses
    assert abs(gap - 0.31) < 0.02, f'expected the mid-span gap, got {gap:.3f}'


def test_a_lane_border_is_preferred_over_its_centerline():
    ego, lane = _ego(), _lane(20.0)
    geom, note = plan_geometry(ego, [lane], _borders(), C)
    assert geom is not None, note
    # Border sits at y=18.25, so the line stops short of that, not of y=20.
    assert geom[0][1] < 18.25, note
    assert 'border' in note, note
