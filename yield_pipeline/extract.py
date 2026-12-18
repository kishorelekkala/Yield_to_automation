"""
Epic 1 - base data extraction.

Takes raw features out of QGIS (or a test fixture) and produces a Junction:
intersection centerlines confirmed, arms identified and named N/S/E/W,
movements classified by turn, regulatory elements resolved via re_id.

A "feature" here is a plain dict::

    {"attributes": {...column -> value...}, "geometry": [(x, y), ...]}

so this module stays testable without QGIS.
"""

from __future__ import annotations

from typing import Dict, Iterable, List, Optional, Sequence, Tuple

from . import geometry as geo
from .config import PipelineConfig, DEFAULT_CONFIG, normalise_code, split_multi
from .model import (Arm, Junction, Movement, PriorityClass, RegulatoryElement,
                    TurnType)

CARDINALS = ("N", "E", "S", "W")


class ExtractionError(Exception):
    pass


# ------------------------------------------------------------- partition ----

def _attr(feature: dict, name: str, default=None):
    return feature.get("attributes", {}).get(name, default)


def _str_attr(feature: dict, name: str) -> str:
    value = _attr(feature, name)
    return "" if value is None else str(value).strip()


def partition_features(features: Sequence[dict], cfg: PipelineConfig
                       ) -> Tuple[List[dict], List[dict], List[dict],
                                  List[dict], List[str]]:
    """Split the selection by lane_type.

    Returns (centerlines, regulatory elements, VRU crossings, road borders,
    warnings). Road borders carry no yield_to of their own but are used to
    locate the junction centre.
    """
    s = cfg.schema
    centerlines, reg_elements, vru, borders, warnings = [], [], [], [], []
    unhandled: Dict[str, int] = {}

    from .config import road_ids_with_centerlines, vru_kind
    carriageways = road_ids_with_centerlines(features, s)

    for feat in features:
        lane_type = _str_attr(feat, s.lane_type).lower()
        line_type = _str_attr(feat, s.line_type).lower()

        # A bicycle lane is two linestrings sharing a road_id, lane_type
        # cycle or road_cycle, with no centerline of their own. road_cycle
        # means that edge is SHARED with a vehicle lane - so it is both the
        # bike lane's boundary and the carriageway's, and it has to be in
        # both lists. Road 8216 in V2 is 100=cycle, 101=road_cycle,
        # 102=road, 10112=centerline: the bike lane lies between 100 and 101,
        # the carriageway between 101 and 102, and the centerline's way_id
        # names 101 as its own border.
        #
        # An earlier version treated these as kerbs whenever the road had a
        # centerline, which made every bike lane in V2 and TEST_100 invisible.
        if vru_kind(feat.get('attributes', {}), s):
            vru.append(feat)
            if lane_type in s.road_border_values:
                borders.append(feat)
        elif lane_type == s.centerline_value.lower():
            centerlines.append(feat)
        elif lane_type == s.regulatory_element_value.lower():
            reg_elements.append(feat)
        elif lane_type in cfg.schema.road_border_values:
            borders.append(feat)
        else:
            key = lane_type or f"(no {s.lane_type} value)"
            unhandled[key] = unhandled.get(key, 0) + 1

    for lane_type, count in sorted(unhandled.items()) if cfg.rules.data_quality_warnings else []:
        warnings.append(
            f"{count} feature(s) with lane_type '{lane_type}' are not handled "
            f"by the pipeline and were skipped")

    return centerlines, reg_elements, vru, borders, warnings


def confirm_intersection(centerlines: Sequence[dict], cfg: PipelineConfig
                         ) -> Tuple[List[dict], List[str]]:
    """Stage 1 gate: keep only centerlines whose lane_morphology is intersection."""
    s = cfg.schema
    keep, warnings = [], []
    for feat in centerlines:
        morph = _str_attr(feat, s.lane_morphology).lower()
        if morph == s.intersection_value.lower():
            keep.append(feat)
        else:
            warnings.append(
                f"centerline {_str_attr(feat, s.road_id)}/"
                f"{_str_attr(feat, s.way_id)}: {s.lane_morphology}='{morph or 'empty'}' "
                f"- NOT at an intersection, excluded from the rule engine")
    return keep, warnings


# --------------------------------------------------- regulatory elements ----

def build_reg_index(reg_features: Sequence[dict], cfg: PipelineConfig
                    ) -> Dict[str, RegulatoryElement]:
    """re_id -> RegulatoryElement, with sign codes normalised."""
    s = cfg.schema
    index: Dict[str, RegulatoryElement] = {}
    # In fresh mode a duplicate old de341 must not shadow a real sign/light.
    # Put old waits first so real regulatory elements take precedence.
    from .wait_lines import is_de341
    if cfg.wait_lines.fresh_generation:
        reg_features=sorted(reg_features,key=lambda f:not is_de341(f,cfg))
    for feat in reg_features:
        re_id = _str_attr(feat, s.re_id)
        if not re_id:
            continue
        line_sub = _str_attr(feat, s.line_sub)
        codes = [normalise_code(c)
                 for c in split_multi(line_sub, s.multi_value_separators)]
        if not codes and line_sub:
            codes = [normalise_code(line_sub)]
        index[re_id] = RegulatoryElement(
            re_id=re_id,
            line_type=_str_attr(feat, s.line_type) or None,
            line_sub=line_sub or None,
            codes=codes,
            geometry=feat.get("geometry"),
            raw=feat.get("attributes", {}),
        )
    return index


def linked_reg_ids(feature: dict, cfg: PipelineConfig) -> List[str]:
    """The re_ids a centerline names in its traffic_rule cell."""
    raw = _attr(feature, cfg.schema.traffic_rule)
    return split_multi(raw, cfg.schema.multi_value_separators)


def classify_reg_elements(elements: Sequence[RegulatoryElement],
                          cfg: PipelineConfig
                          ) -> Tuple[PriorityClass, Optional[str], bool, bool, dict]:
    """Return (class, plate_variants, is_signal, had_explicit_sign, signals).

    Every 1002 plate on the approach is returned, not just the last one seen:
    the plates belong to individual lanes, and two lanes on one approach that
    disagree are a data error the caller has to be able to report.
    """
    codes = cfg.signs
    priority = PriorityClass.UNREGULATED
    plates: List[str] = []
    is_signal = False
    explicit = False
    
    signals = {"normal": False, "left_controlled": False, 
               "left_green": False, "right_controlled": False}

    for elem in elements:
        is_tl = (elem.line_type or "").lower() == cfg.schema.traffic_light_value
        
        if is_tl or elem.has_code(codes.traffic_light):
            is_signal = True
            if elem.has_code(codes.traffic_light):
                signals["normal"] = True
                
        if elem.has_code(codes.light_left_controlled):
            is_signal = True
            signals["left_controlled"] = True
            
        if elem.has_code(codes.light_left_green):
            is_signal = True
            signals["left_green"] = True
            
        if elem.has_code(codes.light_right_controlled):
            is_signal = True
            signals["right_controlled"] = True

        if elem.has_code(codes.priority_road) or elem.has_code(codes.priority_at_next):
            priority = PriorityClass.PRIORITY
            explicit = True
        elif elem.has_code(codes.stop_sign):
            priority = (PriorityClass.YIELD if cfg.rules.stop_equals_yield
                        else PriorityClass.STOP)
            explicit = True
        elif elem.has_code(codes.yield_sign):
            priority = PriorityClass.YIELD
            explicit = True
            
        variant = elem.plate_variant(codes.supplementary_prefix)
        if variant and variant not in plates:
            plates.append(variant)

    return priority, tuple(plates), is_signal, explicit, signals


# ------------------------------------------------------------------ arms ----

def cluster_arms(bearings: Sequence[float], tolerance: float,
                 max_arms: int = 4) -> List[float]:
    """Group endpoint bearings into arm bearings (circular mean per cluster).

    Clusters closer together than the tolerance are one arm whose lanes fan
    out; beyond it they are separate legs. With `max_arms` set, the closest
    pair is merged repeatedly until at most that many remain - which is only
    right when the number is actually known. It defaults to no limit, because
    a junction does not have to have four arms and forcing it to destroys
    real ones. See GeometryConfig.max_arms.
    """
    import math

    clusters: List[List[float]] = []
    for b in sorted(bearings):
        placed = False
        for cluster in clusters:
            mean = _circular_mean(cluster)
            if abs(geo.normalise_angle(b - mean)) <= tolerance:
                cluster.append(b)
                placed = True
                break
        if not placed:
            clusters.append([b])

    if len(clusters) > 1:
        first, last = _circular_mean(clusters[0]), _circular_mean(clusters[-1])
        if abs(geo.normalise_angle(first - last)) <= tolerance:
            clusters[0].extend(clusters.pop())

    while max_arms and len(clusters) > max_arms:
        best = None
        for i in range(len(clusters)):
            for j in range(i + 1, len(clusters)):
                gap = abs(geo.normalise_angle(
                    _circular_mean(clusters[i]) - _circular_mean(clusters[j])))
                if best is None or gap < best[0]:
                    best = (gap, i, j)
        _, i, j = best
        clusters[i].extend(clusters.pop(j))

    return [_circular_mean(c) for c in clusters]


def _circular_mean(bearings: Sequence[float]) -> float:
    import math
    sx = sum(math.sin(math.radians(b)) for b in bearings)
    sy = sum(math.cos(math.radians(b)) for b in bearings)
    return math.degrees(math.atan2(sx, sy)) % 360.0


def name_arms(bearings: Sequence[float]) -> Dict[str, float]:
    """Assign N/E/S/W to arm bearings, best fit first; extras get A5, A6..."""
    scored = []
    for b in bearings:
        for card in CARDINALS:
            ideal = {"N": 0.0, "E": 90.0, "S": 180.0, "W": 270.0}[card]
            scored.append((abs(geo.normalise_angle(b - ideal)), b, card))
    scored.sort()

    out: Dict[str, float] = {}
    used_bearings, used_cards = set(), set()
    for _, b, card in scored:
        if b in used_bearings or card in used_cards:
            continue
        out[card] = b
        used_bearings.add(b)
        used_cards.add(card)

    extra = 5
    for b in bearings:
        if b not in used_bearings:
            out[f"A{extra}"] = b
            extra += 1
    return out


def _arm_for_bearing(arms: Dict[str, float], b: float) -> str:
    return min(arms, key=lambda name: abs(geo.normalise_angle(b - arms[name])))


def lane_side(centre: geo.Point, arm_bearing: float, point: geo.Point) -> float:
    import math
    rad = math.radians(arm_bearing)
    right_x, right_y = math.cos(rad), -math.sin(rad)
    vx, vy = point[0] - centre[0], point[1] - centre[1]
    return vx * right_x + vy * right_y


def endpoint_role(side: float, cfg: PipelineConfig) -> Optional[str]:
    g = cfg.geometry
    if abs(side) < g.lane_side_min_offset:
        return None
    inbound_is_left = g.right_hand_traffic
    on_left = side < 0
    if on_left:
        return "entry" if inbound_is_left else "exit"
    return "exit" if inbound_is_left else "entry"


def way_id_says_reversed(way_id: str, pts: Sequence[geo.Point],
                         cfg: PipelineConfig) -> Optional[bool]:
    g = cfg.geometry
    if not g.use_way_id_convention:
        return None

    digits = "".join(ch for ch in str(way_id) if ch.isdigit())
    if len(digits) < g.way_id_prefix_digits:
        return None
    try:
        prefix = int(digits[:g.way_id_prefix_digits])
    except ValueError:
        return None

    if prefix in g.way_id_forward_prefixes:
        wants_increasing_x = True
    elif prefix in g.way_id_reverse_prefixes:
        wants_increasing_x = False
    else:
        return None

    dx = pts[-1][0] - pts[0][0]
    length = geo.polyline_length(pts)
    if length <= 0 or abs(dx) / length < g.way_id_min_dx_ratio:
        return None

    drawn_increasing_x = dx > 0
    return drawn_increasing_x != wants_increasing_x


def border_side_says_reversed(way_id: str, road_id: str,
                              pts: Sequence[geo.Point], borders,
                              cfg: PipelineConfig
                              ) -> Tuple[Optional[bool], Optional[str]]:
    """Direction from which side the lane's OWN named border sits on.

    A centerline's way_id is min(left_border, right_border) + "12", so it
    names one of its two borders. The assigner's scenario table fixes which
    side that border lies on - every chain is listed rightmost to leftmost in
    the frame of its first lane, and the sign of each lane_number says which
    lanes run with that frame and which against it. Working that through all
    23 scenarios gives one side per border number, with no contradictions.

    Unlike the old prefix table this says nothing about the map's axes. It
    compares the lane with a line lying beside it, so it holds at any road
    angle - a north-south road is read exactly as well as an east-west one.

    Returns (flip?, why-not) - the second only when it cannot answer.
    """
    g = cfg.geometry
    prefix = str(way_id or "")
    suffix = cfg.wait_lines.centerline_id_suffix
    if not prefix.endswith(suffix):
        return None, None
    prefix = prefix[: -len(suffix)]
    want = g.named_border_side.get(prefix)
    if want is None:
        return None, None

    s = cfg.schema
    match = [b for b in borders
             if str((b.get("attributes") or {}).get(s.way_id) or "") == prefix
             and str((b.get("attributes") or {}).get(s.road_id) or "") == str(road_id)]
    if not match:
        return None, (f"border {prefix} of this road is not in the selection, "
                      f"so the direction had to be read from the geometry "
                      f"instead - select that border line too")

    mid = len(pts) // 2
    here = pts[max(0, mid - 1)]
    head = geo.bearing(here, pts[min(len(pts) - 1, mid + 1)])
    best, best_d = None, None
    for b in match:
        for q in geo.densify(b.get("geometry") or [], 1.0):
            d = geo.distance(here, q)
            if best_d is None or d < best_d:
                best, best_d = q, d
    if best is None:
        return None, None
    rel = geo.normalise_angle(geo.bearing(here, best) - head)
    drawn_side = "right" if rel > 0 else "left"
    return drawn_side != want, None


def orient_movement(pts: List[geo.Point], centre: geo.Point,
                    named: Dict[str, float], cfg: PipelineConfig,
                    way_id: str = "", road_id: str = "",
                    borders=()) -> Tuple[List[geo.Point], str,
                                         Optional[str]]:
    if not cfg.geometry.infer_travel_direction:
        return pts, "digitised order", None

    first_arm = _arm_for_bearing(named, geo.bearing(centre, pts[0]))
    last_arm = _arm_for_bearing(named, geo.bearing(centre, pts[-1]))

    first_role = endpoint_role(
        lane_side(centre, named[first_arm], pts[0]), cfg)
    last_role = endpoint_role(
        lane_side(centre, named[last_arm], pts[-1]), cfg)

    if first_role == "entry" and last_role == "exit":
        geom_flip, geom_how = False, "lane side"
    elif first_role == "exit" and last_role == "entry":
        geom_flip, geom_how = True, "lane side"
    elif first_role == "entry" or last_role == "exit":
        geom_flip, geom_how = False, "lane side (one end)"
    elif first_role == "exit" or last_role == "entry":
        geom_flip, geom_how = True, "lane side (one end)"
    else:
        geom_flip, geom_how = None, None

    # The border rule first: it is the only one of the three that is read
    # from the road itself rather than from the map's axes.
    side_flip, side_gap = border_side_says_reversed(
        way_id, road_id, pts, borders, cfg)
    if side_flip is not None:
        how = "named border" + (" (reversed)" if side_flip else "")
        note = None
        if geom_flip is not None and geom_flip != side_flip:
            how = "named border, lane position disagrees" + (
                " (reversed)" if side_flip else "")
            note = (f"way_id {way_id} and the lane's position on the road "
                    f"disagree; following the border the way_id names")
        return (list(reversed(pts)) if side_flip else pts), how, note

    # The named border was not in the selection: say which one, so it can be
    # added rather than the lane being guessed at.
    way_flip = way_id_says_reversed(way_id, pts, cfg) if cfg.geometry.use_way_id_convention else None
    if way_flip is not None:
        note = side_gap
        how = "way_id" + (" (reversed)" if way_flip else "")
        if geom_flip is not None and geom_flip != way_flip:
            how = "way_id, geometry disagrees" + (" (reversed)" if way_flip else "")
            note = (f"way_id {way_id} and the lane's position on the road "
                    f"disagree about which way it travels; following the "
                    f"way_id convention. Worth checking this lane by eye")
        return (list(reversed(pts)) if way_flip else pts), how, note

    if geom_flip is not None:
        suffix = " (reversed)" if geom_flip else ""
        return ((list(reversed(pts)) if geom_flip else pts),
                geom_how + suffix, side_gap)

    return pts, "digitised order (fallback)", (
        "both ends sit on the road axis, so the direction of travel could not "
        "be read from the geometry; drawing order was used instead")


def _junction_centre(movement_geoms: Sequence[Sequence[geo.Point]],
                     border_geoms: Sequence[Sequence[geo.Point]]) -> geo.Point:
    pts = [p for line in movement_geoms for p in line]
    if border_geoms:
        pts += [p for line in border_geoms for p in line]
    if not pts:
        return (0.0, 0.0)
    xs = [p[0] for p in pts]
    ys = [p[1] for p in pts]
    return ((min(xs) + max(xs)) / 2.0, (min(ys) + max(ys)) / 2.0)


# ------------------------------------------------------------ movements -----

def classify_turn(points: Sequence[geo.Point], cfg: PipelineConfig) -> TurnType:
    """Turn type from the heading change along the centerline."""
    g = cfg.geometry
    delta = geo.normalise_angle(
        geo.heading_at_end(points) - geo.heading_at_start(points))
    if abs(delta) <= g.straight_max_deg:
        return TurnType.STRAIGHT
    if abs(delta) >= g.uturn_min_deg:
        return TurnType.U_TURN
    return TurnType.RIGHT if delta > 0 else TurnType.LEFT


def movement_signal(feat, elements, turn, cfg):
    """Only a matching, directly linked directional signal controls this movement."""
    _, _, _, _, flags = classify_reg_elements(elements, cfg)
    left = turn is TurnType.LEFT and flags["left_controlled"]
    right = turn is TurnType.RIGHT and flags["right_controlled"]
    if left or right:
        return "protected", "linked directional signal"
    raw = _attr(feat, "protected", False)
    if str(raw).strip().lower() in ("true", "1", "yes"):
        return "protected", "explicit legacy attribute"
    if flags["normal"]:
        return "permissive", "linked normal signal"
    if flags["left_green"]:
        return "unknown", "linked green arrow: phase not established"
    return "unknown", "no matching linked signal"


def build_junction(features: Sequence[dict],
                   cfg: PipelineConfig = DEFAULT_CONFIG) -> Junction:
    s = cfg.schema
    from .wait_lines import is_de341
    (centerlines, reg_features, vru_features, border_features,
     warnings) = partition_features(features, cfg)

    if not centerlines:
        raise ExtractionError(
            f"No features with {s.lane_type}='{s.centerline_value}' in the selection.")

    junction_lines, morph_warnings = confirm_intersection(centerlines, cfg)
    warnings.extend(morph_warnings)
    if not junction_lines:
        raise ExtractionError(
            f"None of the selected centerlines carry "
            f"{s.lane_morphology}='{s.intersection_value}'. "
            f"The selection is not an intersection.")

    reg_index = build_reg_index(reg_features, cfg)

    geometries = [f["geometry"] for f in junction_lines]
    centre = geo.centroid(geometries)

    border_geoms = [f["geometry"] for f in border_features
                    if len(f.get("geometry") or []) >= 2]
    if border_geoms:
        centre = _junction_centre(geometries, border_geoms)

    endpoint_bearings: List[float] = []
    for line in geometries:
        endpoint_bearings.append(geo.bearing(centre, line[0]))
        endpoint_bearings.append(geo.bearing(centre, line[-1]))
    arm_bearings = cluster_arms(endpoint_bearings, cfg.geometry.arm_cluster_tolerance_deg,
                               cfg.geometry.max_arms)
    named = name_arms(arm_bearings)

    movements: List[Movement] = []
    arm_elements: Dict[str, List[RegulatoryElement]] = {k: [] for k in named}

    for feat in junction_lines:
        pts = list(feat["geometry"])
        if len(pts) < 2:
            warnings.append(
                f"centerline {_str_attr(feat, s.road_id)}/{_str_attr(feat, s.way_id)}:"
                f" degenerate geometry, skipped")
            continue

        direction_attr = _str_attr(feat, s.direction).lower()
        if direction_attr in ("backward", "reverse", "-1"):
            pts = list(reversed(pts))
            how = "direction column"
        elif direction_attr in ("forward", "1"):
            how = "direction column"
        else:
            pts, how, note = orient_movement(
                pts, centre, named, cfg, _str_attr(feat, s.way_id),
                _str_attr(feat, s.road_id), border_features)
            if note:
                warnings.append(
                    f"centerline {_str_attr(feat, s.road_id)}/"
                    f"{_str_attr(feat, s.way_id)}: {note}")

        entry = _arm_for_bearing(named, geo.bearing(centre, pts[0]))
        exit_ = _arm_for_bearing(named, geo.bearing(centre, pts[-1]))

        turn_attr = _str_attr(feat, s.turn_intent).lower()
        if turn_attr in ("left", "right", "straight", "u_turn"):
            turn = TurnType(turn_attr)
        else:
            turn = classify_turn(pts, cfg)

        re_ids = linked_reg_ids(feat, cfg)
        elements = [reg_index[r] for r in re_ids if r in reg_index]
        if cfg.rules.data_quality_warnings:
            for missing in [r for r in re_ids if r not in reg_index]:
                warnings.append(
                    f"centerline {_str_attr(feat, s.road_id)}/{_str_attr(feat, s.way_id)}:"
                    f" {s.traffic_rule} names re_id '{missing}' but no "
                    f"{s.regulatory_element_value} with that {s.re_id} is in the selection")
        arm_elements.setdefault(entry, []).extend(elements)

        # The sign on THIS lane. An arm is not reliably one road: at V2
        # junction 302 every one of the eight arms carries a DE 306 lane and a
        # DE 205 lane at once, so the arm's class is whichever element is read
        # last and the DE 306 is lost. That is why 10200_10012 (DE 306) was
        # made to give way to 10220_10012 (DE 205).
        lane_priority = None
        if elements:
            _p, _pl, _sig, _explicit, _s = classify_reg_elements(elements, cfg)
            if _explicit and not _sig:
                lane_priority = _p

        lane_raw = _attr(feat, s.lane_index)
        try:
            lane_idx = int(lane_raw) if lane_raw not in (None, "") else 0
        except (TypeError, ValueError):
            lane_idx = 0

        control, source = movement_signal(feat, elements, turn, cfg)
        movements.append(Movement(
            feature_id=str(_attr(feat, "fid", None)
                           or f"{_str_attr(feat, s.road_id)}/{_str_attr(feat, s.way_id)}"),
            road_id=_str_attr(feat, s.road_id),
            way_id=_str_attr(feat, s.way_id),
            geometry=pts,
            entry_arm=entry,
            exit_arm=exit_,
            turn=turn,
            lane_index=lane_idx,
            signal_group=_str_attr(feat, s.signal_group) or None,
            protected=control == "protected",
            at_zebra_crossing=any(
                e.has_code(cfg.signs.zebra_crossing) for e in elements),
            signal_control=control,
            signal_source=source,
            own_priority=lane_priority,
            reg_ids=re_ids,
            raw=feat.get("attributes", {}),
            # Read the dot_path generated by correct_lane_direction.py
            dot_path=_str_attr(feat, "dot_path"),
            direction_source=how,
            start_side=lane_side(centre, named[entry], pts[0]),
            end_side=lane_side(centre, named[exit_], pts[-1]),
        ))

    if cfg.rules.include_vru_crossings:
        # One crossing, one arm. A crossing is often drawn as two or more
        # parallel lines sharing a road_id, and the arm used to be picked for
        # each line on its own, from the bearing of its own midpoint. Where a
        # crossing sits near the boundary between two arm sectors, the halves
        # came out on DIFFERENT arms - and since the arm decides which signal
        # phase the crossing runs in, each half was then declared green for
        # the half of the traffic that should have been clear of it. Berlin:
        # crossing 9093 was given to a north-south arm for one way_id and an
        # east-west arm for the other, so both the straight-through traffic
        # and the turners were told to give way to the same crossing.
        group_mid: Dict[str, list] = {}
        for feat in vru_features:
            pts = list(feat.get("geometry") or [])
            if len(pts) < 2:
                continue
            key = _str_attr(feat, s.road_id) or str(id(feat))
            group_mid.setdefault(key, []).extend([pts[0], pts[-1]])
        group_arm = {
            key: _arm_for_bearing(named, geo.bearing(
                centre, (sum(p[0] for p in ends) / len(ends),
                         sum(p[1] for p in ends) / len(ends))))
            for key, ends in group_mid.items()}
        for feat in vru_features:
            pts = list(feat.get("geometry") or [])
            if len(pts) < 2:
                continue
            mid = ((pts[0][0] + pts[-1][0]) / 2, (pts[0][1] + pts[-1][1]) / 2)
            key = _str_attr(feat, s.road_id) or str(id(feat))
            arm = group_arm.get(key) or _arm_for_bearing(named,
                                                         geo.bearing(centre, mid))
            own = _arm_for_bearing(named, geo.bearing(centre, mid))
            if own != arm:
                warnings.append(
                    f"crossing {key}/{_str_attr(feat, s.way_id)}: this line "
                    f"points at arm {own} but the crossing as a whole sits on "
                    f"arm {arm}; the crossing's own arm is used")
            movements.append(Movement(
                feature_id=str(_attr(feat, "fid", None)
                               or f"{_str_attr(feat, s.road_id)}/{_str_attr(feat, s.way_id)}"),
                road_id=_str_attr(feat, s.road_id),
                way_id=_str_attr(feat, s.way_id),
                geometry=pts,
                entry_arm=arm,
                exit_arm=arm,
                turn=TurnType.STRAIGHT,
                is_vru=True,
                signal_group=_str_attr(feat, s.signal_group) or None,
                # A crossing's own traffic light was never read: only lanes
                # got their regulatory elements. Carry them so the phase can
                # come from the pedestrian signal where the map has one,
                # instead of being guessed from which arm the crossing is on.
                reg_ids=linked_reg_ids(feat, cfg),
                signal_control=("signalised"
                                if any((e.line_type or "").lower()
                                       == s.traffic_light_value
                                       for e in (reg_index.get(r) for r
                                                 in linked_reg_ids(feat, cfg))
                                       if e is not None)
                                else "unknown"),
                raw=feat.get("attributes", {}),
            ))

    arms: Dict[str, Arm] = {}
    signalised = False
    for name, brg in named.items():
        priority, plates, is_signal, explicit, signals = classify_reg_elements(
            arm_elements.get(name, []), cfg)
        signalised = signalised or is_signal
        arms[name] = Arm(
            name=name,
            bearing_deg=brg,
            priority=PriorityClass.SIGNALISED if is_signal else priority,
            reg_elements=arm_elements.get(name, []),
            plate_variant=plates[0] if plates else None,
            plate_variants=plates,
            explicit_sign=explicit,
            signal_normal=signals["normal"],
            signal_left_controlled=signals["left_controlled"],
            signal_left_green=signals["left_green"],
            signal_right_controlled=signals["right_controlled"]
        )

    junction = Junction(centre=centre, arms=arms, movements=movements,
                        signalised=signalised, warnings=warnings)
                        
    junction.has_controlled_left = any(a.signal_left_controlled for a in junction.arms.values())
    junction.has_controlled_right = any(a.signal_right_controlled for a in junction.arms.values())
    junction.has_left_green = any(a.signal_left_green for a in junction.arms.values())
    
    _resolve_real_approaches(junction, cfg)
    _inherit_lane_priority_across_splits(junction, cfg)
    _assign_vru_source_arms(junction, cfg)
    _apply_plate(junction, cfg)
    _check_consistency(junction, cfg)
    return junction


# ------------------------------------------------- Epic 4: 1002-xx plate ----

def plate_roles(junction: Junction, arm_name: str,
                cfg: PipelineConfig) -> Dict[str, str]:
    """Which arm plays each part of the pictogram, seen from `arm_name`.

    The driver stands on that approach facing the junction, so the arm
    opposite is 'front', the one 90 deg to the left is 'left' and 90 deg to
    the right is 'right'. Junctions are rarely square, hence the tolerance.
    """
    here = junction.arms[arm_name]
    want = {"front": 180.0, "left": 90.0, "right": -90.0}
    roles: Dict[str, str] = {"back": arm_name}

    # Every (arm, role) pair, cheapest first, each arm and each role used
    # once. An arm whose best role is already taken falls back to its next
    # best instead of being dropped.
    #
    # It used to take the first claim and discard the loser outright: on a
    # skewed junction the W arm's closest role was 'front', N was closer, and
    # W then never fell back to 'right' - so 'right' went missing and every
    # back-to-right plate on that approach was thrown away as "names an arm
    # this junction does not have".
    pairs = []
    for name, arm in junction.arms.items():
        if name == arm_name:
            continue
        rel = geo.normalise_angle(arm.bearing_deg - here.bearing_deg)
        for role, target in want.items():
            off = abs(geo.normalise_angle(rel - target))
            if off <= cfg.signs.plate_role_tolerance_deg:
                pairs.append((off, role, name))
    pairs.sort()
    used_arms = set()
    for _off, role, name in pairs:
        if role in roles or name in used_arms:
            continue
        roles[role] = name
        used_arms.add(name)
    return roles


def read_plate(junction: Junction, arm_name: str, variant: str,
               cfg: PipelineConfig):
    """(priority arms, stub arm) that this plate names, or None.

    The plate is read against the arm that carries it. The same priority road
    shows a different variant on every approach, so a junction-wide variant
    is a category error - one is decoded per arm and the answers compared.
    """
    course = cfg.signs.plate_course.get(variant)
    if not course:
        return None
    roles = plate_roles(junction, arm_name, cfg)
    ends = [roles.get(r) for r in course[:2]]
    if any(e is None for e in ends):
        return None
    stub = roles.get(course[2]) if len(course) > 2 else None
    return frozenset(ends), stub


def _apply_plate(junction: Junction, cfg: PipelineConfig) -> None:
    votes: Dict[frozenset, List[str]] = {}
    for name, arm in junction.arms.items():
        for variant in (arm.plate_variants or ()):
            if variant not in cfg.signs.plate_course:
                junction.warnings.append(
                    f"arm {name}: unknown supplementary plate variant '{variant}'")
                continue
            read = read_plate(junction, name, variant, cfg)
            if read is None:
                junction.warnings.append(
                    f"arm {name}: plate {variant} names an arm this junction "
                    f"does not have; ignored")
                continue
            votes.setdefault(read[0], []).append(f"{name}:{variant}")
        if len(set(arm.plate_variants or ())) > 1:
            junction.warnings.append(
                f"arm {name} carries more than one 1002 plate "
                f"{sorted(set(arm.plate_variants))} - lanes on one approach "
                f"share a viewpoint, so they should agree")
    if not votes:
        return

    best = max(votes, key=lambda road: len(votes[road]))
    if len(votes) > 1:
        detail = "; ".join(
            f"{'-'.join(sorted(road))} from {', '.join(who)}"
            for road, who in sorted(votes.items(), key=lambda kv: -len(kv[1])))
        junction.warnings.append(
            f"the 1002 plates disagree about the priority road: {detail} "
            f"- using {'-'.join(sorted(best))}; check the arms of the "
            f"outvoted plates")

    # The plate hangs on every lane of the approach, but it draws ONE course.
    # Only the lanes that actually travel that course carry the priority road
    # through the junction, and they get the claim - not their neighbours on
    # the same approach heading somewhere else.
    for mv in junction.movements:
        if mv.is_vru:
            continue
        if {mv.entry_arm, mv.exit_arm} == set(best):
            mv.on_priority_course = True

    prio_arms = set(best)
    for name, arm in junction.arms.items():
        if arm.priority == PriorityClass.SIGNALISED:
            continue
        on_road = name in prio_arms
        # An arm on the priority road must see the course start at its own
        # side ("von unten"), i.e. a -10 or -20 plate. An arm off it must see
        # -11 or -21. That falls straight out of the geometry, so a mismatch
        # is a sign or a plate on the wrong lane.
        for variant in (arm.plate_variants or ()):
            course = cfg.signs.plate_course.get(variant)
            if course and ("back" in course[:2]) != on_road:
                junction.warnings.append(
                    f"arm {name}: plate {variant} reads as "
                    f"{'on' if 'back' in course[:2] else 'off'} the priority "
                    f"road, but the junction's plates put the road through "
                    f"{'-'.join(sorted(prio_arms))}")
        if on_road:
            if not arm.explicit_sign:
                arm.priority = PriorityClass.PRIORITY
            elif arm.priority != PriorityClass.PRIORITY:
                junction.warnings.append(
                    f"arm {name}: the 1002 plates put the priority road "
                    f"through this arm but its own sign says "
                    f"{arm.priority.name}")
        elif not arm.explicit_sign:
            arm.priority = PriorityClass.YIELD


def _check_consistency(junction: Junction, cfg: PipelineConfig) -> None:
    classes = {a.priority for a in junction.arms.values()}
    if PriorityClass.PRIORITY in classes and len(classes) == 1:
        junction.warnings.append(
            "every arm is signed as priority road - right-of-way is ambiguous; "
            "falling back to right-before-left between them")
    if (PriorityClass.PRIORITY in classes
            and PriorityClass.UNREGULATED in classes):
        unsigned = [n for n, a in junction.arms.items()
                    if a.priority == PriorityClass.UNREGULATED]
        junction.warnings.append(
            f"arms {unsigned} carry no sign while another arm is a priority road; "
            f"treating them as yield arms (DE 205 implied)")
        for n in unsigned:
            junction.arms[n].priority = PriorityClass.YIELD

    if (PriorityClass.YIELD in classes
            and PriorityClass.UNREGULATED in classes
            and PriorityClass.PRIORITY not in classes):
        unsigned = sorted(n for n, a in junction.arms.items()
                          if a.priority == PriorityClass.UNREGULATED)
        yielding = sorted(n for n, a in junction.arms.items()
                          if a.priority == PriorityClass.YIELD)
        junction.warnings.append(
            f"no priority sign (DE 306/301) anywhere at this junction. "
            f"Arms {yielding} carry a give-way instruction and arms {unsigned} "
            f"do not, so {unsigned} are being treated as the priority arms by "
            f"default. Check that against the junction: if {unsigned} should "
            f"also give way, the give-way marking is missing from the data")

def _resolve_real_approaches(junction, cfg) -> None:
    """Follow each lanelet back to where its driver actually came from.

    Past a split the intersection lanelet is a short stub, and its entry arm is
    only wherever its own start happens to point. At V2 junction 302
    10202_10012 is 11 m of S->A6 and 10208_10012 is 13.56 m of E->A6, and both
    classify as STRAIGHT. Joined to the lanelets feeding them they are
    A7->A6 and A5->A6 - approaches exactly 180 deg apart, one turning right and
    one turning left into the same exit. Not a right-before-left pair at all:
    a left turn giving way to oncoming traffic.

    Only predecessors inside the junction are followed, so a stub fed straight
    off an ordinary approach road keeps its own arm.
    """
    if not cfg.geometry.follow_predecessor_approach:
        return
    snap = cfg.geometry.point_snap
    starts = {}
    for mv in junction.movements:
        if not mv.is_vru and len(mv.geometry) >= 2:
            starts.setdefault(mv.entry_arm, None)

    def feeder(mv):
        """The lanelet whose driver continues into this one.

        Touching is not enough. Geestland shares 141 of its 158 intersection
        endpoints, so at a busy node several lanelets end where this one
        starts and most of them are other streams, not this driver's own past.
        The one that continues arrives pointing the way this one leaves.
        """
        leaving = geo.bearing(mv.geometry[0], mv.geometry[1])
        best = None
        best_off = cfg.wait_lines.upstream_heading_deg
        for other in junction.movements:
            if other is mv or other.is_vru or len(other.geometry) < 2:
                continue
            if geo.distance(other.geometry[-1], mv.geometry[0]) > snap:
                continue
            arriving = geo.bearing(other.geometry[-2], other.geometry[-1])
            off = abs(geo.normalise_angle(arriving - leaving))
            if off < best_off:
                best, best_off = other, off
        return best

    for mv in junction.movements:
        if mv.is_vru or len(mv.geometry) < 2:
            continue
        seen = {id(mv)}
        root = mv
        for _hop in range(6):
            up = feeder(root)
            if up is None or id(up) in seen:
                break
            seen.add(id(up))
            root = up
        # A chain that ends up entering and leaving by the same arm has
        # followed the wrong lanelet back; no driver does that.
        if root is mv or root.entry_arm == mv.entry_arm \
                or root.entry_arm == mv.exit_arm:
            continue
        mv.approach_arm = mv.entry_arm
        mv.entry_arm = root.entry_arm
        arm = junction.arms.get(mv.entry_arm)
        exit_arm = junction.arms.get(mv.exit_arm)
        if arm is not None and exit_arm is not None:
            heading_in = (arm.bearing_deg + 180.0) % 360.0
            rel = geo.normalise_angle(exit_arm.bearing_deg - heading_in)
            if abs(rel) <= cfg.geometry.straight_max_deg:
                mv.turn = TurnType.STRAIGHT
            elif rel > 0:
                mv.turn = TurnType.RIGHT
            else:
                mv.turn = TurnType.LEFT


def _inherit_lane_priority_across_splits(junction, cfg) -> None:
    """A branch with no sign of its own takes the sign of the lane feeding it.

    Past a split the plate stands before the fork, not on each branch, so the
    branch has to look back one lane - "go back to the previous center line
    from that line and check that symbol as well".
    """
    for _round in range(4):            # a split of a split, and so on
        changed = False
        for mv in junction.movements:
            if mv.is_vru or mv.own_priority is not None or len(mv.geometry) < 2:
                continue
            for other in junction.movements:
                if other is mv or other.is_vru or other.own_priority is None:
                    continue
                if geo.distance(other.geometry[-1], mv.geometry[0]) \
                        <= cfg.geometry.point_snap:
                    mv.own_priority = other.own_priority
                    changed = True
                    break
        if not changed:
            break


def _assign_vru_source_arms(junction, cfg) -> None:
    """Give each bike lane the arm of the road it runs along.

    A bike lane is two linestrings sharing a road_id with no centerline of
    their own, and it carries whatever sign that road carries - "checking what
    symbol the road elements have in the starting". Its own geometry sits
    beside the junction and points at a different arm entirely: road 8216's
    bike lane lies on arm E, but road 8216 arrives from arm S, and S is the
    one holding DE 306.

    Where the road has no centerline here - 193 of Berlin's bike lanes - the
    arm the line itself points at is used instead.
    """
    by_road = {}
    for mv in junction.movements:
        if not mv.is_vru and mv.road_id:
            by_road.setdefault(mv.road_id, mv.entry_arm)
    for mv in junction.movements:
        if mv.is_vru:
            mv.source_arm = by_road.get(mv.road_id) or mv.entry_arm


def _resolve_real_approaches(junction, cfg) -> None:
    """Follow each lanelet back to where its driver actually came from.

    Past a split the intersection lanelet is a short stub, and its entry arm is
    only wherever its own start happens to point. At V2 junction 302
    10202_10012 is 11 m of S->A6 and 10208_10012 is 13.56 m of E->A6, and both
    classify as STRAIGHT. Joined to the lanelets feeding them they are
    A7->A6 and A5->A6 - approaches exactly 180 deg apart, one turning right and
    one turning left into the same exit. Not a right-before-left pair at all:
    a left turn giving way to oncoming traffic.

    Only predecessors inside the junction are followed, so a stub fed straight
    off an ordinary approach road keeps its own arm.
    """
    if not cfg.geometry.follow_predecessor_approach:
        return
    snap = cfg.geometry.point_snap
    starts = {}
    for mv in junction.movements:
        if not mv.is_vru and len(mv.geometry) >= 2:
            starts.setdefault(mv.entry_arm, None)

    def feeder(mv):
        """The lanelet whose driver continues into this one.

        Touching is not enough. Geestland shares 141 of its 158 intersection
        endpoints, so at a busy node several lanelets end where this one
        starts and most of them are other streams, not this driver's own past.
        The one that continues arrives pointing the way this one leaves.
        """
        leaving = geo.bearing(mv.geometry[0], mv.geometry[1])
        best = None
        best_off = cfg.wait_lines.upstream_heading_deg
        for other in junction.movements:
            if other is mv or other.is_vru or len(other.geometry) < 2:
                continue
            if geo.distance(other.geometry[-1], mv.geometry[0]) > snap:
                continue
            arriving = geo.bearing(other.geometry[-2], other.geometry[-1])
            off = abs(geo.normalise_angle(arriving - leaving))
            if off < best_off:
                best, best_off = other, off
        return best

    for mv in junction.movements:
        if mv.is_vru or len(mv.geometry) < 2:
            continue
        seen = {id(mv)}
        root = mv
        for _hop in range(6):
            up = feeder(root)
            if up is None or id(up) in seen:
                break
            seen.add(id(up))
            root = up
        # A chain that ends up entering and leaving by the same arm has
        # followed the wrong lanelet back; no driver does that.
        if root is mv or root.entry_arm == mv.entry_arm \
                or root.entry_arm == mv.exit_arm:
            continue
        mv.approach_arm = mv.entry_arm
        mv.entry_arm = root.entry_arm
        arm = junction.arms.get(mv.entry_arm)
        exit_arm = junction.arms.get(mv.exit_arm)
        if arm is not None and exit_arm is not None:
            heading_in = (arm.bearing_deg + 180.0) % 360.0
            rel = geo.normalise_angle(exit_arm.bearing_deg - heading_in)
            if abs(rel) <= cfg.geometry.straight_max_deg:
                mv.turn = TurnType.STRAIGHT
            elif rel > 0:
                mv.turn = TurnType.RIGHT
            else:
                mv.turn = TurnType.LEFT


def _inherit_lane_priority_across_splits(junction, cfg) -> None:
    """A branch with no sign of its own takes the sign of the lane feeding it.

    Past a split the plate stands before the fork, not on each branch, so the
    branch has to look back one lane - "go back to the previous center line
    from that line and check that symbol as well".
    """
    for _round in range(4):            # a split of a split, and so on
        changed = False
        for mv in junction.movements:
            if mv.is_vru or mv.own_priority is not None or len(mv.geometry) < 2:
                continue
            for other in junction.movements:
                if other is mv or other.is_vru or other.own_priority is None:
                    continue
                if geo.distance(other.geometry[-1], mv.geometry[0]) \
                        <= cfg.geometry.point_snap:
                    mv.own_priority = other.own_priority
                    changed = True
                    break
        if not changed:
            break


def _assign_vru_source_arms(junction, cfg) -> None:
    """Give each bike lane the arm of the road it runs along.

    A bike lane is two linestrings sharing a road_id with no centerline of
    their own, and it carries whatever sign that road carries - "checking what
    symbol the road elements have in the starting". Its own geometry sits
    beside the junction and points at a different arm entirely: road 8216's
    bike lane lies on arm E, but road 8216 arrives from arm S, and S is the
    one holding DE 306.

    Where the road has no centerline here - 193 of Berlin's bike lanes - the
    arm the line itself points at is used instead.
    """
    by_road = {}
    for mv in junction.movements:
        if not mv.is_vru and mv.road_id:
            by_road.setdefault(mv.road_id, mv.entry_arm)
    for mv in junction.movements:
        if mv.is_vru:
            mv.source_arm = by_road.get(mv.road_id) or mv.entry_arm


def _assign_lane_priorities(junction, cfg) -> None:
    """Give each lane the sign it carries itself, then inherit where it has none.

    An arm is not reliably one road. At V2 junction 302 all eight arms carry
    both a DE 306 lane and a DE 205 lane, so the arm's class is decided by
    whichever element is read last and the DE 306 is thrown away - which is
    why 10200_10012 (DE 306) was made to give way to 10220_10012 (DE 205).

    A lane with no sign of its own takes the sign of the lane that feeds it:
    past a split the plate stands before the fork, not on each branch.
    """
    for mv in junction.movements:
        if mv.is_vru or not mv.reg_ids:
            continue
        elements = [e for e in (junction.reg_index.get(r) for r in mv.reg_ids)
                    if e is not None] if hasattr(junction, "reg_index") else []
        if not elements:
            elements = [e for e in mv.elements] if hasattr(mv, "elements") else []
        if elements:
            priority, _plates, is_signal, explicit, _sig = \
                classify_reg_elements(elements, cfg)
            if explicit and not is_signal:
                mv.own_priority = priority

    # Inherit across a split: a branch with no sign takes its feeder's.
    unsigned = [m for m in junction.movements
                if not m.is_vru and m.own_priority is None]
    for mv in unsigned:
        start = mv.geometry[0]
        for other in junction.movements:
            if other is mv or other.is_vru or other.own_priority is None:
                continue
            if geo.distance(other.geometry[-1], start) <= cfg.geometry.point_snap:
                mv.own_priority = other.own_priority
                break
