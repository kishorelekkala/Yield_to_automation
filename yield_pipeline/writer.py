"""
Epic 6 - output generation.

Formats the yield_to cell and builds the yield-line geometries that get
rendered on the QGIS canvas.
"""

from __future__ import annotations

from typing import Dict, List, Sequence, Tuple

from . import geometry as geo
from .config import PipelineConfig, DEFAULT_CONFIG
from .conflicts import first_conflict_distance
from .model import Movement, PipelineResult

Point = Tuple[float, float]


def format_item(movement: Movement, cfg: PipelineConfig) -> str:
    """One entry in a yield_to cell.

    A vehicle lane is written  road_id_way_id  (e.g. 1026_10012).
    A pedestrian or cycle crossing is written with its road_id ALONE, because
    a crossing is identified by its road and has no lane number to give.
    """
    if movement.is_vru:
        item = cfg.output.vru_item_template.format(road_id=movement.road_id,
                                                   way_id=movement.way_id)
    else:
        item = cfg.output.item_template.format(road_id=movement.road_id,
                                               way_id=movement.way_id)
    return f'"{item}"' if cfg.output.quote_items else item


def format_yield_to(targets: Sequence[Movement],
                    cfg: PipelineConfig = DEFAULT_CONFIG) -> str:
    """Render the whole cell for one centerline."""
    if not targets:
        return cfg.output.write_empty_as

    from .config import vru_kind
    # Original legacy annotation: pedestrian road_id, cycle road_id_way_id.
    #
    # A cycle crossing is drawn as two edges sharing a road_id, and the edge
    # named is the one THIS lane meets - not the lower-numbered of the two.
    # Crossing 12662 is 12662_100 for one approach and 12662_500 for another,
    # because they reach it from opposite sides. Collapsing the pair to its
    # minimum named the wrong edge for whichever approach met the other one.
    items=[]
    for t in targets:
        kind=vru_kind(t.raw,cfg.schema)
        if kind=='pedestrian': item=str(t.road_id)
        elif kind=='cycle': item=cfg.output.item_template.format(road_id=t.road_id,way_id=t.way_id)
        else:
            items.append(format_item(t,cfg)); continue
        items.append(f'"{item}"' if cfg.output.quote_items else item)

    if cfg.output.deduplicate:
        seen, unique = set(), []
        for item in items:
            if item not in seen:
                seen.add(item)
                unique.append(item)
        items = unique
        
    if cfg.output.sort_items:
        items.sort()
        
    return cfg.output.item_separator.join(items)


def build_yield_to_map(result: PipelineResult,
                       cfg: PipelineConfig = DEFAULT_CONFIG) -> Dict[str, str]:
    """feature_id -> the string to write into the yield_to column."""
    out: Dict[str, str] = {}
    for movement in result.junction.movements:
        if movement.is_vru:
            continue
        out[movement.feature_id] = format_yield_to(
            result.yield_to.get(movement.feature_id, []), cfg)
    return out


def yield_line_geometry(movement: Movement, result: PipelineResult,
                        cfg: PipelineConfig = DEFAULT_CONFIG
                        ) -> Tuple[Point, Point]:
    """LEGACY diagnostic only. Never use as a regulatory wait line."""
    g = cfg.geometry
    earliest = float("inf")
    for rel in result.relations:
        if rel.ego is not movement:
            continue
        hits = geo.polyline_intersections(movement.geometry, rel.other.geometry)
        for hit in hits:
            earliest = min(earliest, geo.distance_along(movement.geometry, hit))
        if not hits:
            # merge case: use the closest approach between the two paths
            for pa in geo.densify(movement.geometry, 2.0):
                for pb in geo.densify(rel.other.geometry, 2.0):
                    if geo.distance(pa, pb) <= g.conflict_clearance * 2:
                        earliest = min(earliest,
                                       geo.distance_along(movement.geometry, pa))
                        break

    total = geo.polyline_length(movement.geometry)
    if earliest == float("inf"):
        s = max(0.0, total * 0.25)
    else:
        s = max(0.0, earliest - g.yield_line_setback)
    return geo.perpendicular_at(movement.geometry, s, g.yield_line_half_width)


def build_yield_lines(result: PipelineResult,
                      cfg: PipelineConfig = DEFAULT_CONFIG
                      ) -> List[Dict]:
    """A short bar across each yielding centerline, where the driver waits.

    Placed a setback before the first point of conflict on that movement, so
    it lands at the hold line rather than inside the junction.
    """
    lines: List[Dict] = []
    for movement in result.junction.movements:
        targets = result.yield_to.get(movement.feature_id, [])
        if movement.is_vru or not targets:
            continue

        p1, p2 = yield_line_geometry(movement, result, cfg)
        lines.append({
            "feature_id": movement.feature_id,
            "road_id": movement.road_id,
            "way_id": movement.way_id,
            "movement": movement.key,
            "turn": movement.turn.value,
            "yield_count": len(targets),
            "yield_to": format_yield_to(targets, cfg),
            "geometry": [p1, p2],
        })
    return lines


def summarise(result: PipelineResult, cfg: PipelineConfig = DEFAULT_CONFIG) -> str:
    """Human-readable report for the QGIS log panel."""
    j = result.junction
    control_str = 'signalised' if j.signalised else 'sign / unregulated'
    
    if j.has_controlled_left and j.has_controlled_right:
        control_str += " (controlled left & right)"
    elif j.has_controlled_left:
        control_str += " (controlled left)"
    elif j.has_controlled_right:
        control_str += " (controlled right)"
        
    if j.has_left_green:
        control_str += " [left green arrow present]"
    out = [
        "Junction summary",
        f"  centre        : ({j.centre[0]:.2f}, {j.centre[1]:.2f})",
        f"  control       : {control_str}",
        f"  arms          : " + ", ".join(
            f"{name} {arm.bearing_deg:.0f}deg({arm.priority.name}"
            + (f", plate {'+'.join(arm.plate_variants)}"
               if arm.plate_variants else "") + ")"
            for name, arm in sorted(j.arms.items())),
        f"  movements     : {len([m for m in j.movements if not m.is_vru])}"
        f" ({len([m for m in j.movements if m.is_vru])} VRU crossings)",
        f"  yield relations: {len(result.relations)}",
        "",
        "yield_to assignments",
    ]
    for movement in sorted((m for m in j.movements if not m.is_vru),
                           key=lambda m: m.key):
        targets = result.yield_to.get(movement.feature_id, [])
        cell = format_yield_to(targets, cfg) or "(none)"
        out.append(f"  {movement.key:<10} {movement.turn.value:<9} -> {cell}"
                   + (f" [{movement.signal_control}: {movement.signal_source}]" if j.signalised else ""))
        # Prove each target really is met. A yield entry is only ever created
        # for a pair whose paths CROSS or MERGE, and the kind is shown here so
        # that can be checked rather than taken on trust.
        for target in targets:
            kind = next((rel.conflict.value for rel in result.relations
                         if rel.ego is movement and rel.other is target), "?")
            name = (f"{target.road_id}" if target.is_vru
                    else f"{target.road_id}_{target.way_id}")
            what = ("pedestrian/cycle crossing" if target.is_vru
                    else f"centerline {target.key}")
            out.append(f"       meets {name:<14} {kind:<6} {what}")

    # Left turns are the manoeuvre people check first, and "it did not yield
    # to the oncoming car" is nearly always one of two things: the oncoming
    # arm was not recognised as oncoming, or the paths were judged not to
    # meet. Both are shown here rather than left to be guessed at.
    from .rules import is_oncoming, approach_heading, relative_arm_angle
    from .model import TurnType
    lefts = [m for m in j.movements if not m.is_vru and m.turn is TurnType.LEFT]
    if lefts:
        out.append("")
        out.append("left turns - do they give way to oncoming traffic?")
        for mv in sorted(lefts, key=lambda m: m.key):
            opposite = [n for n in j.arms
                        if n != mv.entry_arm
                        and is_oncoming(j, mv.entry_arm, n, cfg)]
            if not opposite:
                angles = ", ".join(
                    f"{n}{relative_arm_angle(j, mv.entry_arm, n):+.0f}deg"
                    for n in sorted(j.arms) if n != mv.entry_arm)
                out.append(f"  {mv.key:<9} NO oncoming arm within "
                           f"{cfg.geometry.ahead_max_deg:.0f}deg of straight ahead "
                           f"({angles})")
                continue
            arm = opposite[0]
            from_arm = [t.key for t in result.yield_to.get(mv.feature_id, [])
                        if not t.is_vru and t.entry_arm == arm]
            others = [m.key for m in j.movements
                      if not m.is_vru and m.entry_arm == arm]
            if from_arm:
                out.append(f"  {mv.key:<9} yes - gives way to {', '.join(sorted(from_arm))}")
            elif others:
                why = sorted({d["reason"] for d in result.decisions
                              if d.get("ego") == mv.key
                              and d.get("other") in others
                              and not d.get("yields")})
                out.append(f"  {mv.key:<9} NO - oncoming arm is {arm} "
                           f"({', '.join(others)}) but: "
                           f"{'; '.join(why) or 'those movements were never compared'}")
            else:
                out.append(f"  {mv.key:<9} oncoming arm {arm} has no movement selected")

    if result.warnings:
        out.append("")
        out.append("warnings")
        for w in result.warnings:
            out.append(f"  ! {w}")
    return "\n".join(out)
