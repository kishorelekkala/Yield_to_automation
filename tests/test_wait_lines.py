"""
MP-468 - wait lines: re_id attached, centerline linked, yield_to aligned.

Run with pytest, or directly:  python tests/test_wait_lines.py
"""

from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from yield_pipeline import (DEFAULT_CONFIG, ReIdAllocator, build_junction,  # noqa: E402
                            build_yield_to_map, evaluate, is_wait_line,
                            plan_wait_lines)
from yield_pipeline import geometry as geo                                 # noqa: E402
from tests.fixtures import make_junction, movement_geometry                # noqa: E402

RBL = [("S", "N"), ("E", "W"), ("E", "N")]


def _planned_geometry(features, arm, to_arm):
    """Where the planner actually puts the wait line for arm->to_arm.

    Built by running the planner itself, so a fixture can never drift away
    from the placement rule it is meant to exercise.
    """
    _, plan = _plan(features)
    key = f"{arm}->{to_arm}"
    for rec in plan.new_lines:
        if rec["owner"]["movement"] == key:
            return rec["geometry"]
    raise AssertionError(f"planner produced no wait line for {key}")


def _wait_line(re_id, arm, to_arm, at=None, code="(de341)", fid=None,
               features=None):
    """A wait line for the arm->to_arm lane.

    With `at` it is placed at that raw arc length, for the rejection tests.
    Otherwise it is placed exactly where the planner would put it, so the
    test asks "is a correct line adopted?" rather than "is this one spot
    adopted?".
    """
    if at is not None:
        p1, p2 = geo.perpendicular_at(movement_geometry(arm, to_arm), at, 1.25)
        coords = [p1, p2]
    else:
        coords = _planned_geometry(features if features is not None
                                   else make_junction(RBL), arm, to_arm)
    return {"attributes": {"fid": fid or f"wl_{re_id}",
                           "lane_type": "regulatory_element",
                           "line_type": "traffic_sign",
                           "line_sub": code, "re_id": re_id, "yield_to": None},
            "geometry": coords}


def _fids(features):
    for i, f in enumerate(features):
        f["attributes"].setdefault("fid", f"f{i}")
    return features


def _plan(features, extra=(), existing_ids=("re_975",), fresh=False):
    features = _fids(features)
    for f in features:
        if f["attributes"].get("lane_type")=="centerline": f["attributes"]["direction"]="forward"
    res = evaluate(build_junction(features + list(extra)), DEFAULT_CONFIG)
    regs = [f for f in features + list(extra)
            if f["attributes"].get("lane_type") == "regulatory_element"]
    from shapely.geometry import LineString
    # Model actual left/right borders, with explicit per-centerline way IDs.
    for i, mv in enumerate(res.junction.movements):
        if mv.is_vru: continue
        for name,offset in [('left_border',1.75),('right_border',-1.75)]:
            bid=f'{mv.way_id}_{name}'
            mv.raw[name]=bid
            border=LineString(mv.geometry).offset_curve(offset)
            regs.append({'attributes':{'fid':bid,'road_id':mv.road_id,
                          'way_id':bid,'lane_type':'road'},'geometry':list(border.coords)})
    alloc = ReIdAllocator(list(existing_ids)
                          + [f["attributes"].get("re_id") for f in regs])
    from copy import deepcopy
    cfg=deepcopy(DEFAULT_CONFIG)
    cfg.wait_lines.fresh_generation=fresh
    return res, plan_wait_lines(res, regs, alloc, cfg)


def _mv(res, key):
    return next(m for m in res.junction.movements if m.key == key)


def _row(plan, key):
    return next(r for r in plan.rows if r.movement.key == key)


# ----------------------------------------------------------------- create ---

def test_new_wait_line_per_yielding_lane_only():
    res, plan = _plan(make_junction(RBL))
    yielding = {m.key for m in res.junction.movements
                if res.yield_to.get(m.feature_id)}
    assert {l["owner"]["movement"] for l in plan.new_lines} == yielding
    assert {r.status for r in plan.rows} == {"new"}


def test_new_re_ids_continue_the_highest_number():
    _, plan = _plan(make_junction(RBL))
    ids = sorted(l["attributes"]["re_id"] for l in plan.new_lines)
    assert ids[0] == "re_976", ids


def test_new_wait_line_yield_to_equals_centerline_yield_to():
    res, plan = _plan(make_junction(RBL))
    cells = build_yield_to_map(res)
    for line in plan.new_lines:
        mv = _mv(res, line["owner"]["movement"])
        assert line["attributes"]["yield_to"] == cells[mv.feature_id]
        assert line["attributes"]["yield_to"]          # never empty


def test_new_re_id_is_appended_to_traffic_rule():
    res, plan = _plan(make_junction(RBL, {"S": ["de205"]}))
    mv = _mv(res, "S->N")
    rid = _row(plan, "S->N").re_id
    # the existing sign link is kept, the wait line is added after it
    assert plan.traffic_rule[mv.feature_id] == f"RE_S_SIGN,{rid}"


def test_new_wait_line_is_a_traffic_sign_regulatory_element():
    _, plan = _plan(make_junction(RBL))
    a = plan.new_lines[0]["attributes"]
    assert a["lane_type"] == "regulatory_element"
    assert a["line_type"] == "traffic_sign"
    assert a["line_sub"] == "de341"   # written without brackets
    assert is_wait_line(plan.new_lines[0])


def test_stop_arm_gets_only_conflict_wait_line():
    _, plan = _plan(make_junction(RBL, {"S": ["de206"], "E": ["de306"]}))
    line = next(l for l in plan.new_lines if l["owner"]["movement"] == "S->N")
    assert line["attributes"]["line_sub"] == "de341"


def test_new_wait_line_sits_across_its_own_lane_before_the_conflict():
    res, plan = _plan(make_junction(RBL))
    line = next(l for l in plan.new_lines if l["owner"]["movement"] == "S->N")
    mv = _mv(res, "S->N")
    assert geo.polyline_intersections(line["geometry"], mv.geometry)


# --------------------------------------------------------------- existing ---

def test_linked_wait_line_is_updated_not_duplicated():
    feats = make_junction(RBL)
    s_n = next(f for f in feats if f["attributes"]["way_id"] == "WSN")
    s_n["attributes"]["traffic_rule"] = "re_500"
    res, plan = _plan(feats, [_wait_line("re_500", "S", "N", at=30.0)])
    row = _row(plan, "S->N")
    assert (row.status, row.re_id) == ("linked", "re_500")
    assert _mv(res, "S->N").feature_id not in plan.traffic_rule   # already there
    assert plan.updates["wl_re_500"] == build_yield_to_map(res)[_mv(res, "S->N").feature_id]
    assert all(l["owner"]["movement"] != "S->N" for l in plan.new_lines)


def test_valid_unlinked_wait_line_is_matched_and_linked():
    res, plan = _plan(make_junction(RBL), [_wait_line("re_600", "S", "N")])
    row = _row(plan, "S->N")
    assert (row.status, row.re_id) == ("matched", "re_600")
    assert plan.traffic_rule[_mv(res, "S->N").feature_id] == "re_600"


def test_wait_line_on_another_arm_is_not_matched():
    res, plan = _plan(make_junction(RBL), [_wait_line("re_600", "E", "W", at=39.65)])
    assert _row(plan, "S->N").status == "new"


def test_wait_line_too_far_from_the_lane_is_not_matched():
    res, plan = _plan(make_junction(RBL),
                      [_wait_line("re_600", "S", "N", at=25.0)])
    assert _row(plan, "S->N").status == "new"


def test_shared_linked_wait_line_is_flagged_not_reassigned():
    feats=make_junction([("S","N"),("S","E"),("E","W")])
    for f in feats:
        if f['attributes'].get('way_id') in ('WSN','WSE'):
            f['attributes']['traffic_rule']='re_700'
    res,plan=_plan(feats,[_wait_line('re_700','S','N')])
    assert 'wl_re_700' not in plan.updates
    assert any('shared existing de341' in w for w in plan.warnings)


def test_unlinked_wait_line_on_non_yielding_lane_not_changed():
    res,plan=_plan(make_junction(RBL),[_wait_line('re_800','E','W',at=39.65)])
    assert not res.yield_to.get(_mv(res,'E->W').feature_id)
    assert 'wl_re_800' not in plan.updates


def test_wait_line_without_re_id_gets_one():
    wl = _wait_line("", "S", "N")
    res, plan = _plan(make_junction(RBL), [wl])
    rid = plan.re_id_fixes["wl_"]
    assert _row(plan, "S->N").re_id == rid
    assert plan.traffic_rule[_mv(res, "S->N").feature_id] == rid


# ------------------------------------------------------------- recognition --

def test_sign_post_is_not_a_wait_line():
    post = _wait_line("re_1", "S", "N")
    post["geometry"] = [(0.0, 0.0), (0.1, 0.1)]
    assert not is_wait_line(post)


def test_priority_sign_line_is_not_a_wait_line():
    assert not is_wait_line(_wait_line("re_1", "S", "N", code="(de306)"))


def test_code_spellings():
    for code in ("(de341)", "DE 341", "de_341", "341", "de112,(de341)"):
        assert is_wait_line(_wait_line("re_1", "S", "N", code=code)), code


def test_allocator_skips_used_ids_and_keeps_prefix():
    alloc = ReIdAllocator(["re_9", "re_10", "RE_S_SIGN", None])
    assert [alloc.next(), alloc.next()] == ["re_11", "re_12"]
    assert ReIdAllocator([], "re_").next() == "re_1"


# =================================================================== runner

if __name__ == "__main__":
    failures = 0
    for name, fn in sorted(globals().items()):
        if not name.startswith("test_") or not callable(fn):
            continue
        try:
            fn()
            print(f"PASS  {name}")
        except AssertionError as exc:
            failures += 1
            print(f"FAIL  {name}\n      {exc}")
        except Exception as exc:                      # noqa: BLE001
            failures += 1
            print(f"ERROR {name}\n      {type(exc).__name__}: {exc}")
    print(f"\n{failures} failure(s)")
    sys.exit(1 if failures else 0)


def test_generated_attributes_survive_the_writer_validator():
    """What the planner builds must be exactly what the writer accepts.

    These two drifted apart once: the planner wrote line_sub as 'de341' while
    the writer still demanded '(de341)', and every run died at the last step.
    The writer also silently dropped routing and related_centerline, so they
    never reached the layer. Both are checked here.
    """
    from yield_pipeline.qgis_adapter import wait_line_attributes
    from yield_pipeline.config import DEFAULT_CONFIG as C

    _, plan = _plan(make_junction(RBL))
    assert plan.new_lines, 'expected the planner to produce a wait line'
    for record in plan.new_lines:
        written = wait_line_attributes(record, C)        # raises if they drift
        assert written[C.schema.line_sub] == C.wait_lines.new_code_written
        assert written[C.schema.routing_field] == C.wait_lines.routing_value
        related = written[C.schema.related_centerline_field]
        assert related == record['owner']['centerline']
        assert '_' in related, f'related_centerline must be road_id_way_id, got {related!r}'


def test_border_is_identified_from_the_centerline_way_id():
    """A centerline names its own borders; they are not hunted by distance.

    The map builder sets  centerline_way_id = min(border ids) + "12", so
    10012 belongs to border 100. Searching for "any border within 12 m"
    instead was picking lines on the far side of the junction - that is where
    the 319 cm and 496 cm clearances came from.
    """
    from yield_pipeline.placement import border_prefix, flanking_borders
    from yield_pipeline.config import DEFAULT_CONFIG as C
    from yield_pipeline.model import Movement, TurnType

    for way_id, expected in (("10012", "100"), (20012, "200"), ("70012", "700"),
                             ("10112", "101"), ("20212", "202")):
        assert border_prefix(way_id, C) == expected

    # Not a centerline id -> no border claimed, rather than a wrong guess.
    assert border_prefix("12", C) is None
    assert border_prefix("abc", C) is None

    target = Movement(feature_id="t", road_id="27", way_id="20212",
                      geometry=[(0.0, 0.0), (0.0, 20.0)],
                      entry_arm="S", exit_arm="N", turn=TurnType.STRAIGHT)
    records = [
        {"attributes": {"lane_type": "road", "road_id": "27", "way_id": "202"},
         "geometry": [(-1.75, 0.0), (-1.75, 20.0)]},
        {"attributes": {"lane_type": "road", "road_id": "27", "way_id": "300"},
         "geometry": [(1.75, 0.0), (1.75, 20.0)]},
        # Same way_id but a different road: must NOT be adopted.
        {"attributes": {"lane_type": "road", "road_id": "99", "way_id": "202"},
         "geometry": [(40.0, 0.0), (40.0, 20.0)]},
    ]
    borders = flanking_borders(target, records, C)
    assert len(borders) == 2
    xs = {round(p[0], 2) for b, _way in borders for p in b}
    assert xs == {-1.75, 1.75}, f'picked the wrong borders: {xs}'
    # Each border is returned with its own way_id, so the note can name the
    # edge the line actually stopped at rather than the lane's lower border.
    assert {way for _b, way in borders} == {'202', '300'}

    # No border for that road -> nothing claimed.
    assert flanking_borders(target, [records[2]], C) == []
