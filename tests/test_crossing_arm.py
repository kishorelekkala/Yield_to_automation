"""A crossing drawn as two parallel lines must be given ONE arm.

Berlin: crossing 9093 straddled the boundary between two arm sectors, so its
two way_ids were assigned opposite arms. The arm decides which signal phase a
crossing runs in, so each half was then declared green for the half of the
traffic that should have been clear of it - and straight-through movements
were told to give way to a crossing that was in fact held at red.
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from yield_pipeline.config import DEFAULT_CONFIG as C
from yield_pipeline.extract import build_junction

S = C.schema


def _lane(road, way, pts):
    return {"attributes": {S.lane_type: S.centerline_value,
                           S.lane_morphology: S.intersection_value,
                           S.road_id: road, S.way_id: way, "fid": f"f{road}{way}"},
            "geometry": pts}


def _crossroads():
    """Four arms, so the sector boundaries sit on the diagonals."""
    return [
        _lane("1", "20012", [(1.75, -30.0), (1.75, 30.0)]),
        _lane("2", "10012", [(-1.75, 30.0), (-1.75, -30.0)]),
        _lane("3", "20012", [(-30.0, -1.75), (30.0, -1.75)]),
        _lane("4", "10012", [(30.0, 1.75), (-30.0, 1.75)]),
    ]


def _crossing(way, pts):
    return {"attributes": {S.lane_type: "cycle", S.road_id: "9093",
                           S.way_id: way, "fid": f"c{way}"},
            "geometry": pts}


def test_both_lines_of_one_crossing_get_the_same_arm():
    """The two edges are placed either side of a 45 deg sector boundary."""
    records = _crossroads() + [
        # midpoints (-9.5, -11.0) and (-11.5, -9.0) sit either side of the
        # 225 deg boundary between the south and west sectors
        _crossing("100", [(-7.38, -13.12), (-11.62, -8.88)]),
        _crossing("500", [(-9.38, -11.12), (-13.62, -6.88)]),
    ]
    junction = build_junction(records, C)
    arms = {m.way_id: m.entry_arm for m in junction.movements if m.is_vru}
    assert len(arms) == 2, arms
    assert len(set(arms.values())) == 1, (
        f"one crossing was split across arms {arms}")


def test_two_different_crossings_still_get_their_own_arms():
    records = _crossroads() + [
        _crossing_on("9093", "100", [(-14.0, -2.0), (-14.0, 2.0)]),   # west arm
        _crossing_on("9094", "100", [(-2.0, 14.0), (2.0, 14.0)]),     # north arm
    ]
    junction = build_junction(records, C)
    arms = {m.road_id: m.entry_arm for m in junction.movements if m.is_vru}
    assert len(set(arms.values())) == 2, (
        f"separate crossings must keep their own arms: {arms}")


def _crossing_on(road, way, pts):
    return {"attributes": {S.lane_type: "cycle", S.road_id: road,
                           S.way_id: way, "fid": f"c{road}{way}"},
            "geometry": pts}
