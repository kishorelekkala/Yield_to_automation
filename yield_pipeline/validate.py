"""Decide whether a junction's data is good enough to answer from.

The point of the gate is not tidiness. Every wrong yield_to found during
development came through a silent fallback - the way_id prefix table standing
in for an absent border, a movement with no linked light being read as
unsignalised - and a whole-layer run multiplies those. A junction that cannot
be answered honestly is reported, not guessed at.

Two checks were measured down from blocking to warning, because blocking them
would have stopped work that is actually fine:

  * a missing named border - zero occurrences across four layers once borders
    are scoped by road_id over the whole layer, so it blocks nothing real;
  * a lane with no light of its own at a lit junction - 22 junctions across the
    four layers are mixed, 20 of them in Berlin. Those lanes are handled: the
    lit ones resolve by phase, the rest fall through to the sign ladder.

An empty traffic_rule never blocks. A lane with no sign is what a
right-before-left approach looks like; only a traffic_rule naming an element
that is not in the layer is a gap.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, List, Sequence

from .config import DEFAULT_CONFIG, PipelineConfig, split_multi, vru_kind


@dataclass
class Gap:
    """One missing thing, and what it costs."""

    junction_id: str
    fid: str = ""
    road_id: str = ""
    way_id: str = ""
    lane_type: str = ""
    missing: str = ""
    consequence: str = ""
    blocking: bool = False
    geometry: list = field(default_factory=list)


def _attrs(feature: dict) -> dict:
    return feature.get("attributes") or {}


def _text(feature: dict, field_name: str) -> str:
    value = _attrs(feature).get(field_name)
    return "" if value is None else str(value).strip()


def _empty(value: str, cfg: PipelineConfig) -> bool:
    return value.strip().lower() in cfg.schema.null_values


def _gap(junction_id: str, feature: dict, cfg: PipelineConfig,
         missing: str, consequence: str, blocking: bool) -> Gap:
    s = cfg.schema
    return Gap(junction_id=junction_id,
               fid=_text(feature, "fid"),
               road_id=_text(feature, s.road_id),
               way_id=_text(feature, s.way_id),
               lane_type=_text(feature, s.lane_type),
               missing=missing, consequence=consequence, blocking=blocking,
               geometry=list(feature.get("geometry") or []))


def _is_priority_sign(element: dict, cfg: PipelineConfig) -> bool:
    """A sign that decides who goes first: DE 306, 301, 205 or 206."""
    if not element:
        return False
    codes = cfg.signs
    wanted = (tuple(codes.priority_road) + tuple(codes.priority_at_next)
              + tuple(codes.yield_sign) + tuple(codes.stop_sign))
    s = cfg.schema
    text = (_text(element, s.line_sub) + " " + _text(element, s.line_type)).lower()
    text = text.replace("(", " ").replace(")", " ").replace("de", " de")
    return any(f"de{code}" in text or f" {code}" in text for code in wanted)


def _named_border_prefix(way_id: str, cfg: PipelineConfig) -> str:
    """The border a centerline's way_id names, or "" if it names none."""
    suffix = cfg.wait_lines.centerline_id_suffix
    if not way_id.endswith(suffix):
        return ""
    prefix = way_id[: -len(suffix)]
    if cfg.geometry.named_border_side.get(prefix) is None:
        return ""
    return prefix


def check_junction(junction_id: str, group: Sequence[dict],
                   scope: Sequence[dict], index=None,
                   cfg: PipelineConfig = DEFAULT_CONFIG) -> List[Gap]:
    """Every gap in one junction, blocking ones first."""
    s = cfg.schema
    gaps: List[Gap] = []

    borders: Dict[tuple, bool] = {}
    elements: List[dict] = []
    for feature in scope:
        lane_type = _text(feature, s.lane_type).lower()
        if lane_type == s.regulatory_element_value.lower():
            elements.append(feature)
        elif lane_type in s.road_border_values and not vru_kind(_attrs(feature), s):
            borders[(_text(feature, s.way_id), _text(feature, s.road_id))] = True

    known_re = {_text(f, s.re_id) for f in elements if _text(f, s.re_id)}
    signed_lanes: List[dict] = []
    junction_is_lit = any(
        _text(f, s.line_type).lower() == s.traffic_light_value.lower()
        for f in elements)

    for feature in group:
        for column in (s.road_id, s.way_id, s.lane_type, s.lane_morphology):
            if _empty(_text(feature, column), cfg):
                gaps.append(_gap(
                    junction_id, feature, cfg,
                    f"{column} is empty",
                    "the lane cannot be identified or oriented, so no yield_to "
                    "can be written for this junction", True))

        named = _named_border_prefix(_text(feature, s.way_id), cfg)
        if named and (named, _text(feature, s.road_id)) not in borders:
            gaps.append(_gap(
                junction_id, feature, cfg,
                f"border {named} of this road",
                "direction of travel had to be read from the geometry instead "
                "of from the border the way_id names", False))

        rule = _attrs(feature).get(s.traffic_rule)
        linked: List[str] = []
        for re_id in split_multi(rule, s.multi_value_separators):
            re_id = re_id.strip()
            if _empty(re_id, cfg):
                continue
            if re_id not in known_re:
                gaps.append(_gap(
                    junction_id, feature, cfg,
                    f"re_id {re_id}",
                    f"{s.traffic_rule} names {re_id} but no "
                    f"{s.regulatory_element_value} with that {s.re_id} is in "
                    "the layer, so the sign or light it stands for is invisible",
                    True))
            else:
                linked.append(re_id)

        lane_lit = any(
            _text(index_of(elements, s, re_id), s.line_type).lower()
            == s.traffic_light_value.lower() for re_id in linked)
        lane_signed = any(
            _is_priority_sign(index_of(elements, s, re_id), cfg)
            for re_id in linked)
        if junction_is_lit and not lane_lit:
            if lane_signed:
                signed_lanes.append(feature)
            else:
                gaps.append(_gap(
                    junction_id, feature, cfg,
                    "traffic light on this lane",
                    "this junction is signalised but this lane has no light, "
                    "so it is resolved by signs and right-before-left instead "
                    "of by phase", False))

    for element in elements:
        if _empty(_text(element, s.line_sub), cfg) \
                and _empty(_text(element, s.line_type), cfg):
            gaps.append(_gap(
                junction_id, element, cfg,
                f"{s.line_sub} DE number",
                "the regulatory element carries no DE number, so its arm "
                "cannot be classified", True))

    # A junction where some lanes are signalised and others carry a priority
    # sign instead is neither regime. Answering it would mean guessing which
    # one governs, so it is reported with the lanes named and left alone.
    # Rare: 6 junctions across the four measured layers, 5 of them in Berlin.
    if cfg.rules.block_mixed_light_and_sign and junction_is_lit and signed_lanes:
        for feature in signed_lanes:
            gaps.append(_gap(
                junction_id, feature, cfg,
                "mixed control at this junction",
                "some lanes here have a traffic light and this one has a "
                "priority sign instead, so the junction is not processed",
                True))

    gaps.sort(key=lambda g: not g.blocking)
    return gaps


def index_of(elements: Sequence[dict], schema, re_id: str) -> dict:
    for element in elements:
        value = (element.get("attributes") or {}).get(schema.re_id)
        if value is not None and str(value).strip() == re_id:
            return element
    return {}


def is_blocked(gaps: Sequence[Gap]) -> bool:
    return any(gap.blocking for gap in gaps)
