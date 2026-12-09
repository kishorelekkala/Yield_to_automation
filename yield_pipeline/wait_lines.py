"""
Epic 6 / MP-468 - wait lines.

For every intersection centerline that has to give way:

  1. find its wait line
       a. a wait line already named in the centerline's traffic_rule, or
       b. an unlinked wait line drawn across the start of the centerline,
  2. or plan a new one at the yield-line position, with a fresh re_id,
  3. append the wait line's re_id to the centerline's traffic_rule,
  4. set the wait line's yield_to to the centerline's yield_to.

A wait line that several centerlines start behind (left / straight / right
out of one lane) gets the union of their yield_to values.

Pure Python, no QGIS: the result is a plan the adapter writes out.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

from . import geometry as geo
from .config import DEFAULT_CONFIG, PipelineConfig, normalise_code, split_multi
from .model import Movement, PipelineResult, PriorityClass
from .writer import format_yield_to, build_yield_to_map, yield_line_geometry

Point = Tuple[float, float]

_NUMBERED = re.compile(r"^(.*?)(\d+)$")


# ----------------------------------------------------------------- re_ids ---

class ReIdAllocator:
    """Hands out re_ids that do not clash with any already in the map.

    Continues the highest number in use, keeping its prefix: if the layer
    holds re_975, the next id is re_976. Share one allocator across all
    junctions of a run so two junctions never get the same id.
    """

    def __init__(self, existing: Iterable[str], prefix: str = "re_", *, start_re=None, start_fid=None, existing_fids=()):
        self.used = {str(r).strip() for r in existing if r not in (None, "")}
        self.prefix = prefix
        self.number = 0
        # Do not let an unrelated numeric ID (e.g. "osm_999999") silently
        # change the HD-map re_id prefix. Only advance the configured family.
        best = -1
        for rid in self.used:
            m = _NUMBERED.fullmatch(rid)
            if m and m.group(1).lower() == prefix.lower() and int(m.group(2)) > best:
                best = int(m.group(2))
                self.prefix = m.group(1)
        self.number = max(best, 0) if start_re is None else int(start_re)-1
        self.used_lower = {x.lower() for x in self.used}
        self.used_fids = {int(x) for x in existing_fids if str(x).isdigit()}
        self.fid_number = max(self.used_fids, default=0) if start_fid is None else int(start_fid)-1

    def next_fid(self):
        while True:
            self.fid_number += 1
            if self.fid_number not in self.used_fids:
                self.used_fids.add(self.fid_number)
                return self.fid_number

    def next(self) -> str:
        while True:
            self.number += 1
            rid = f"{self.prefix}{self.number}"
            if rid.lower() not in self.used_lower:
                self.used.add(rid)
                self.used_lower.add(rid.lower())
                return rid


# ------------------------------------------------------------ recognition ---

def _attrs(feature: dict) -> dict:
    return feature.get("attributes", {})


def _text(feature: dict, name: str) -> str:
    value = _attrs(feature).get(name)
    return "" if value is None else str(value).strip()


def is_de341(feature, cfg=DEFAULT_CONFIG):
    s=cfg.schema
    if _text(feature,s.lane_type).lower()!=s.regulatory_element_value.lower(): return False
    if _text(feature,s.line_type).lower()!=s.traffic_sign_value.lower(): return False
    codes={normalise_code(x).removeprefix('de') for x in split_multi(_text(feature,s.line_sub),s.multi_value_separators)}
    return '341' in codes and '294' not in codes


def is_wait_line(feature: dict, cfg: PipelineConfig = DEFAULT_CONFIG) -> bool:
    pts=feature.get('geometry') or []
    return is_de341(feature,cfg) and len(pts)>=2 and geo.polyline_length(pts)>=cfg.wait_lines.min_length


def _distance_to_entry(line: Sequence[Point], movement: Movement,
                       cfg: PipelineConfig) -> float:
    """Closest approach of `line` to the first entry_window metres of movement."""
    w = cfg.wait_lines
    total = geo.polyline_length(movement.geometry)
    window = min(w.entry_window, total)
    steps = max(1, int(window / 0.25))
    entry = [geo.point_at_distance(movement.geometry, window * i / steps)
             for i in range(steps + 1)]
    if geo.polyline_intersections(line, entry):
        return 0.0
    return geo.min_separation(geo.densify(line, 0.25), entry)


# ------------------------------------------------------------------- plan ---

@dataclass
class WaitLineRow:
    """One line of the report: a centerline and the wait line it got."""

    movement: Movement
    re_id: str
    status: str               # linked / matched / new
    wait_feature_id: Optional[str]
    yield_to: str


@dataclass
class WaitLinePlan:
    # existing wait-line feature_id -> new yield_to
    updates: Dict[str, str] = field(default_factory=dict)
    # existing wait lines that had no re_id: feature_id -> assigned re_id
    re_id_fixes: Dict[str, str] = field(default_factory=dict)
    # Optional: existing wait line geometry corrections, in working CRS.
    geometry_updates: Dict[str, List[Point]] = field(default_factory=dict)
    # centerline feature_id -> new traffic_rule (only where it changes)
    traffic_rule: Dict[str, str] = field(default_factory=dict)
    # new wait-line records: {"attributes": {...}, "geometry": [p1, p2]}
    new_lines: List[dict] = field(default_factory=list)
    centerline_yield_to: Dict[str, str] = field(default_factory=dict)
    # approach lanes outside the junction that had to carry a wait line
    # because the intersection lanelet was too short: feature_id -> label
    upstream_carriers: Dict[str, str] = field(default_factory=dict)
    review_lines: List[dict] = field(default_factory=list)
    rows: List[WaitLineRow] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)
    skipped: List[str] = field(default_factory=list)


def _append_re_id(cell, re_id: str, cfg: PipelineConfig) -> Optional[str]:
    """traffic_rule with re_id added, or None if it is already there."""
    parts = split_multi(cell, cfg.schema.multi_value_separators,
                        cfg.schema.null_values)
    if re_id in parts:
        return None
    return ",".join(parts + [re_id])



def _carrier(mv, diagnostic, s):
    """(feature_id, "road_way") of the centerline the wait line sits on.

    Normally the movement's own lanelet. Where that was too short to hold the
    bar the placer moved it onto the approach lane before the split, and the
    line, its yield_to and its re_id all belong to that lane instead.
    """
    rec = diagnostic.get('placed_on') if isinstance(diagnostic, dict) else None
    if not rec:
        return mv.feature_id, f'{mv.road_id}_{mv.way_id}'
    a = rec.get('attributes', {})
    return str(a.get('fid')), f"{a.get(s.road_id)}_{a.get(s.way_id)}"


def plan_wait_lines(result: PipelineResult, candidates: Sequence[dict],
                    allocator: ReIdAllocator,
                    cfg: PipelineConfig = DEFAULT_CONFIG,
                    global_owners=None, upstream=None) -> WaitLinePlan:
    """Fresh primary vehicle de341 plus optional guarded downstream VRU de341; de294 is read-only."""
    from .placement import plan_geometry
    s,w=cfg.schema,cfg.wait_lines
    plan=WaitLinePlan(centerline_yield_to=build_yield_to_map(result,cfg))
    # Retain known old IDs only for link replacement, never for geometry matching.
    old_ids={_text(f,s.re_id) for f in candidates if is_de341(f,cfg) and _text(f,s.re_id)}
    # Do not strip IDs shared with non-de341 controls (ambiguous source data).
    old_ids-={_text(f,s.re_id) for f in candidates if not is_de341(f,cfg) and _text(f,s.re_id)}
    if w.fresh_generation:
        # Reserve even when the caller supplied an incomplete allocator context.
        for f in candidates:
            rid=_text(f,s.re_id)
            if rid:
                allocator.used.add(rid); allocator.used_lower.add(rid.lower())
        for m in result.junction.movements:
            for rid in m.reg_ids:
                allocator.used.add(rid); allocator.used_lower.add(rid.lower())
        candidates=[f for f in candidates if not is_de341(f,cfg)]
    waits=[f for f in candidates if is_wait_line(f,cfg)]
    by_re={}
    for f in candidates:
        if not is_de341(f,cfg): continue
        rid=_text(f,s.re_id)
        if rid: by_re.setdefault(rid,[]).append(f)
    # Do not assign an existing line to another movement by proximity alone.
    movements=[m for m in result.junction.movements if not m.is_vru]
    owners={r:set(fids) for r,fids in (global_owners or {}).items()}
    for m in movements:
        for rid in m.reg_ids:
            owners.setdefault(rid,set()).add(m.feature_id)
    matched=set()
    for mv in sorted(movements,key=lambda m:(m.key,m.feature_id)):
        label=f'{mv.road_id}/{mv.way_id} ({mv.key})'
        targets=result.yield_to.get(mv.feature_id,[])
        cell=plan.centerline_yield_to[mv.feature_id]
        if mv.feature_id in getattr(result, 'skip_primary_ids', set()):
            plan.skipped.append(label+': later split segment; primary belongs to first yielding segment')
            continue
        linked=[f for rid in mv.reg_ids for f in by_re.get(rid,[])]
        if len(linked)>1:
            plan.warnings.append(label+': multiple/duplicate linked de341; review, no new line')
            continue
        if linked:
            f=linked[0]; rid=_text(f,s.re_id); fid=str(_attrs(f).get('fid'))
            legacy=bool(_attrs(f).get('__legacy_review'))
            if len(owners[rid])>1:
                plan.warnings.append(label+': shared existing de341; review attributes, no automatic changes')
                continue
            if legacy:
                if not targets or not is_wait_line(f,cfg):
                    plan.warnings.append(label+': legacy temporary de341 not valid for migration; review dangling link')
                    continue
                geom,note=plan_geometry(mv,targets,candidates,cfg,existing=f['geometry'],upstream=upstream)
                if geom is None:
                    plan.warnings.append(label+': legacy temporary de341 not migrated: '+note)
                    continue
                attrs={k:v for k,v in _attrs(f).items() if k not in ('fid','__layer_id','__legacy_review')}
                attrs.update({s.re_id:rid,s.yield_to:cell,s.line_sub:w.new_code_written})
                plan.new_lines.append({'attributes':attrs,'geometry':geom})
                plan.rows.append(WaitLineRow(mv,rid,'migrate',None,cell))
                plan.warnings.append(label+': validated legacy de341 to migrate with existing re_id')
                continue
            if not targets:
                plan.warnings.append(label+': linked de341 but nothing to yield to; review, no geometry change')
            elif not is_wait_line(f,cfg):
                plan.warnings.append(label+': existing linked de341 has invalid geometry; review, no new line')
            else:
                _,note=plan_geometry(mv,targets,candidates,cfg,existing=f['geometry'],upstream=upstream)
                plan.warnings.append(label+': '+note)
            plan.updates[fid]=cell
            plan.rows.append(WaitLineRow(mv,rid,'linked',fid,cell))
            continue
        # A movement that gives way only to a pedestrian or cycle crossing
        # still has to stop for it, so it still gets a wait line. Only a
        # movement that yields to NOTHING is skipped.
        if not targets:
            decision_reasons=sorted({d['reason'] for d in result.decisions
                if d.get('ego_id')==f'{mv.road_id}/{mv.way_id}' and not d.get('yields')})
            detail='; '+', '.join(decision_reasons) if decision_reasons else '; no evaluated conflict requiring yield'
            plan.skipped.append(label+': nothing to yield to; no new de341 (empty yield_to'+detail+')')
            if w.fresh_generation and any(r in old_ids for r in mv.reg_ids):
                plan.warnings.append(label+': old de341 link retained because no fresh line is required; old geometry ignored')
            continue
        diagnostic={}
        geom,note=plan_geometry(mv,targets,candidates,cfg,diagnostic=diagnostic,upstream=upstream)
        if geom is None:
            plan.skipped.append(label+': '+note)
            if w.fresh_generation and any(r in old_ids for r in mv.reg_ids):
                plan.warnings.append(label+': old de341 link retained because no validated replacement was generated')
            continue
        # Match only an existing unlinked line that passes the same strict
        # geometry validation; never use the old entry-distance heuristic.
        valid=[]
        for f in waits:
            rid=_text(f,s.re_id); fid=str(_attrs(f).get('fid'))
            if rid in owners or fid in matched or _attrs(f).get("__legacy_review"): continue
            if not geo.polyline_intersections(f['geometry'],mv.geometry): continue
            shape,_=plan_geometry(mv,targets,candidates,cfg,existing=f['geometry'],upstream=upstream)
            if shape is not None: valid.append(f)
        if len(valid)>1:
            plan.warnings.append(label+': multiple valid unlinked de341; review, no new line')
            continue
        if valid:
            f=valid[0]; fid=str(_attrs(f).get('fid')); rid=_text(f,s.re_id)
            if not rid:
                rid=allocator.next(); plan.re_id_fixes[fid]=rid
            matched.add(fid); plan.updates[fid]=cell; status='matched'
        else:
            # Do not create a duplicate if an unlinked, misaligned marking
            # actually crosses this movement near the predicted line.
            nearby=[f for f in waits if _text(f,s.re_id) not in owners
                    and not _attrs(f).get("__legacy_review")
                    and str(_attrs(f).get('fid')) not in matched
                    and geo.polyline_intersections(f['geometry'],mv.geometry)
                    and geo.min_separation(geo.densify(f['geometry'],.25),geo.densify(geom,.25))<=w.geometry_warn_distance]
            if nearby:
                plan.warnings.append(label+': nearby unlinked de341 fails validation; review instead of duplicating')
                continue
            rid=allocator.next(); fid=None; status='new'
            # Only these columns carry a value. Every other column of the
            # source layer is created on the output and left NULL.
            plan.new_lines.append({'attributes':{
                s.lane_type:s.regulatory_element_value,
                s.line_type:s.traffic_sign_value,
                s.line_sub:w.new_code_written,
                s.re_id:rid,
                s.yield_to:cell,
                s.routing_field:w.routing_value,
                # Traceability: which centerline this line was made for.
                s.related_centerline_field:_carrier(mv,diagnostic,s)[1],
                'fid':allocator.next_fid(),
                s.road_id:None,s.way_id:None},
                'owner':{'centerline':_carrier(mv,diagnostic,s)[1],'movement':mv.key},
                'geometry':geom})
        if w.fresh_generation:
            parts=split_multi(mv.raw.get(s.traffic_rule),s.multi_value_separators,s.null_values)
            rule=','.join([r for r in parts if r not in old_ids]+[rid])
        else:
            rule=_append_re_id(mv.raw.get(s.traffic_rule),rid,cfg)
        if rule is not None: plan.traffic_rule[mv.feature_id]=rule
        # Where the bar had to go onto the approach lane before the split,
        # that lane carries the line, so it carries its yield_to and its
        # re_id too. The lanelet keeps its own yield_to: it is still the
        # movement that has to give way.
        carrier_fid,carrier_label=_carrier(mv,diagnostic,s)
        if carrier_fid!=mv.feature_id:
            plan.upstream_carriers[carrier_fid]=carrier_label
            plan.centerline_yield_to[carrier_fid]=cell
            rec=diagnostic.get('placed_on') or {}
            up_rule=_append_re_id(rec.get('attributes',{}).get(s.traffic_rule),rid,cfg)
            if up_rule is not None: plan.traffic_rule[carrier_fid]=up_rule
        plan.rows.append(WaitLineRow(mv,rid,status,fid,cell))
        plan.warnings.append(label+': '+note)
    return plan


def summarise_plan(plan: WaitLinePlan) -> str:
    out = ["wait lines",
           f"  {'road/way':<16}{'move':<9}{'status':<9}{'re_id':<12}{'fid':<12}yield_to"]
    assigned={r['attributes'].get('re_id'):r['attributes'].get('fid') for r in plan.new_lines}
    for row in plan.rows:
        mv = row.movement
        out.append(f"  {mv.road_id + '/' + mv.way_id:<16}{mv.key:<9}"
                   f"{row.status:<9}{row.re_id:<12}{str(assigned.get(row.re_id,'-')):<12}{row.yield_to or '(empty)'}")
    out.append(f"  -> {len(plan.new_lines)} new, "
               f"{len(plan.updates)} existing updated, "
               f"{len(plan.traffic_rule)} traffic_rule link(s) added")
    if plan.review_lines:
        out.append(f"  -> {len(plan.review_lines)} diagnostic line(s), REVIEW ONLY; no re_id allocated")
        for rec in plan.review_lines:
            d=rec['diagnostic']
            left=d.get('clearance_left'); right=d.get('clearance_right')
            gaps=', '.join(f'{side}={v:.3f} m' if v is not None else f'{side}=unknown' for side,v in [('left',left),('right',right)])
            out.append(f"  REVIEW {d['road_id']}/{d['way_id']} ({d['movement']}): {d['review_status']}; {gaps}; {d['review_reason']}")
    if plan.skipped:
        out.append(f"  -> {len(plan.skipped)} centerline(s) without generated line")
        out.extend(f"  - {item}" for item in plan.skipped)
    if plan.warnings:
        out.append("")
        out.extend(f"  ! {w}" for w in plan.warnings)
    return "\n".join(out)
