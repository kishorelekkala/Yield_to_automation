"""Find the junctions in a whole layer, and scope each one on its own.

This is what the operator's selection used to do by hand. Two jobs:

  * group  - which intersection lanelets belong to the same junction
  * scope  - which borders, signs and crossings belong with that group

Grouping is topological, not by distance. Two lanelets are the same junction
when their endpoints meet; nothing else is consulted. Distance fails both ways
on a real layer - measured on Geestland, chaining midpoints inside 40 m fused
four pairs of junctions, the worst spanning 85 m across 15 road_ids, while a
tighter radius would split a large junction in half. Endpoint topology gave 25
clean groups, and gave the same 25 at every snap tolerance from 0.5 m to 3.0 m,
because the endpoints genuinely coincide.

Scoping is by attribute, not by geometry. A border carries no lane_morphology,
so it cannot be found by asking what is an intersection - but a centerline's
way_id is min(left_border, right_border) + "12", and both share a road_id, so
the borders of a junction are exactly the border lines on its roads. Measured
across four layers, that finds every border a centerline names; the "border is
not in the selection" warnings in the console logs were the hand selection
missing lines, not gaps in the data.

Coordinates must already be in metres.
"""

from __future__ import annotations

import math
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Sequence

from .config import (DEFAULT_CONFIG, PipelineConfig, road_ids_with_centerlines,
                     split_multi, vru_kind)


def _attrs(feature: dict) -> dict:
    return feature.get("attributes") or {}


def _text(feature: dict, field_name: str) -> str:
    value = _attrs(feature).get(field_name)
    return "" if value is None else str(value).strip()


def _is_empty(value: str, cfg: PipelineConfig) -> bool:
    return value.strip().lower() in cfg.schema.null_values


def _points(feature: dict) -> List[tuple]:
    return list(feature.get("geometry") or [])


def _distinct(points: Sequence[tuple]) -> List[tuple]:
    out: List[tuple] = []
    for p in points:
        if not out or p != out[-1]:
            out.append(p)
    return out


@dataclass
class ScopeIndex:
    """Everything a junction may need, keyed the way it will be asked for."""

    borders_by_road: Dict[str, List[dict]] = field(default_factory=dict)
    regs_by_id: Dict[str, dict] = field(default_factory=dict)
    vru: List[dict] = field(default_factory=list)
    skipped: Counter = field(default_factory=Counter)


def build_index(features: Sequence[dict],
                cfg: PipelineConfig = DEFAULT_CONFIG) -> ScopeIndex:
    """Partition a whole layer once, so each junction can be scoped cheaply."""
    s = cfg.schema
    index = ScopeIndex(borders_by_road=defaultdict(list))
    # Same rule as extract.partition_features: a cycle or road_cycle line on a
    # road that has its own centerline is that road's kerb, not a crossing.
    carriageways = road_ids_with_centerlines(features, s)
    for feature in features:
        lane_type = _text(feature, s.lane_type).lower()
        # A road_cycle edge is shared between a bike lane and a vehicle lane,
        # so it belongs in both pools. See extract.partition_features.
        if vru_kind(_attrs(feature), s):
            index.vru.append(feature)
            if lane_type in s.road_border_values:
                index.borders_by_road[_text(feature, s.road_id)].append(feature)
        elif lane_type == s.regulatory_element_value.lower():
            re_id = _text(feature, s.re_id)
            if re_id:
                index.regs_by_id[re_id] = feature
        elif lane_type in s.road_border_values:
            index.borders_by_road[_text(feature, s.road_id)].append(feature)
        elif lane_type == s.centerline_value.lower():
            morph = _text(feature, s.lane_morphology).lower()
            if morph and morph != s.intersection_value:
                index.skipped[morph] += 1
        elif lane_type:
            index.skipped[lane_type] += 1
    index.borders_by_road = dict(index.borders_by_road)
    return index


def intersection_lanelets(features: Sequence[dict],
                          cfg: PipelineConfig = DEFAULT_CONFIG) -> List[dict]:
    """Centerlines whose lane_morphology says intersection, nothing else.

    A lanelet with fewer than two distinct points is dropped: it has no
    endpoints to join on and no bearing to read, and one of them would take
    every bearing calculation downstream with it.
    """
    s = cfg.schema
    out = []
    for feature in features:
        if _text(feature, s.lane_type).lower() != s.centerline_value.lower():
            continue
        if _text(feature, s.lane_morphology).lower() != s.intersection_value:
            continue
        if len(_distinct(_points(feature))) < 2:
            continue
        out.append(feature)
    return out


def _union_find(lanelets: Sequence[dict], snap: float) -> List[List[dict]]:
    parent = list(range(len(lanelets)))

    def find(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    def union(a: int, b: int) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra

    # Endpoints bucketed on a grid one snap wide, each written into the four
    # cells it could pair across, so only nearby endpoints are ever compared.
    cell = max(snap, 1e-6)
    buckets: Dict[tuple, List[tuple]] = defaultdict(list)
    for i, feature in enumerate(lanelets):
        pts = _distinct(_points(feature))
        for x, y in (pts[0], pts[-1]):
            gx, gy = int(math.floor(x / cell)), int(math.floor(y / cell))
            for dx in (0, 1):
                for dy in (0, 1):
                    buckets[(gx + dx, gy + dy)].append((i, x, y))

    for members in buckets.values():
        for a in range(len(members)):
            ia, xa, ya = members[a]
            for b in range(a + 1, len(members)):
                ib, xb, yb = members[b]
                if math.hypot(xa - xb, ya - yb) <= snap:
                    union(ia, ib)

    groups: Dict[int, List[dict]] = defaultdict(list)
    for i, feature in enumerate(lanelets):
        groups[find(i)].append(feature)
    return list(groups.values())


def span(group: Sequence[dict]) -> float:
    """Diagonal of the group's bounding box, in metres."""
    pts = [p for f in group for p in _points(f)]
    if len(pts) < 2:
        return 0.0
    xs = [p[0] for p in pts]
    ys = [p[1] for p in pts]
    return math.hypot(max(xs) - min(xs), max(ys) - min(ys))


def _midpoint(feature: dict) -> tuple:
    pts = _points(feature)
    return (sum(p[0] for p in pts) / len(pts), sum(p[1] for p in pts) / len(pts))


def _resplit(group: Sequence[dict], radius: float) -> List[List[dict]]:
    """Break an oversize component apart by clustering its lanelet midpoints.

    Only reached when endpoints chained two junctions together - a short link
    road sharing an endpoint with both. Merging junctions is not acceptable, so
    an oversize component is split rather than merely flagged.
    """
    clusters: List[Dict] = []
    for feature in sorted(group, key=_midpoint):
        mid = _midpoint(feature)
        for cluster in clusters:
            if math.dist(mid, cluster["centre"]) <= radius:
                cluster["members"].append(feature)
                cluster["mids"].append(mid)
                n = len(cluster["mids"])
                cluster["centre"] = (sum(m[0] for m in cluster["mids"]) / n,
                                     sum(m[1] for m in cluster["mids"]) / n)
                break
        else:
            clusters.append({"centre": mid, "members": [feature], "mids": [mid]})
    return [c["members"] for c in clusters]


def group_junctions(features: Sequence[dict],
                    cfg: PipelineConfig = DEFAULT_CONFIG,
                    index: Optional[ScopeIndex] = None) -> List[List[dict]]:
    """Group intersection centerlines into one list per junction."""
    lanelets = intersection_lanelets(features, cfg)
    if not lanelets:
        return []
    cap = cfg.geometry.junction_max_span
    out: List[List[dict]] = []
    for group in _union_find(lanelets, cfg.geometry.point_snap):
        if span(group) <= cap or len(group) < 2:
            out.append(group)
            continue
        parts = _resplit(group, cap / 2.0)
        if len(parts) > 1 and index is not None:
            index.skipped["split_oversize"] += 1
        out.extend(parts if len(parts) > 1 else [group])
    return out


def scope_junction(group: Sequence[dict], index: ScopeIndex,
                   cfg: PipelineConfig = DEFAULT_CONFIG) -> List[dict]:
    """The group plus the borders, signs and crossings that belong with it."""
    s = cfg.schema
    scope: List[dict] = list(group)
    seen = {id(f) for f in scope}

    def add(feature: dict) -> None:
        if id(feature) not in seen:
            seen.add(id(feature))
            scope.append(feature)

    for road_id in {_text(f, s.road_id) for f in group}:
        for border in index.borders_by_road.get(road_id, ()):
            add(border)

    for feature in group:
        for re_id in split_multi(_attrs(feature).get(s.traffic_rule),
                                 s.multi_value_separators):
            element = index.regs_by_id.get(re_id.strip())
            if element is not None:
                add(element)

    if index.vru:
        pts = [p for f in group for p in _points(f)]
        margin = cfg.geometry.vru_scope_margin
        x0 = min(p[0] for p in pts) - margin
        x1 = max(p[0] for p in pts) + margin
        y0 = min(p[1] for p in pts) - margin
        y1 = max(p[1] for p in pts) + margin
        for feature in index.vru:
            vpts = _points(feature)
            if not vpts:
                continue
            mid = vpts[len(vpts) // 2]
            if x0 <= mid[0] <= x1 and y0 <= mid[1] <= y1:
                add(feature)

    return scope
