"""
Wait-line placement, following the manual QGIS tool (wait_line.py).

The manual tool works like this:

  1. the user picks the centerline that has to give way (the ego lane),
  2. the user picks the crossing lane in front that it must yield to,
  3. two clicks on the ego lane lock a heading, and the wait line is drawn
     at 90 degrees to it,
  4. the line is 2.5 m long - 1.25 m each side of the ego centerline,
  5. the user slides it back until it sits clear of the thing in front.

Here that is done automatically. For every lane the movement gives way to,
the thing it must not enter is worked out - the marking itself for a
pedestrian or cycle crossing, the near road border for a traffic lane - and
the one the car REACHES FIRST decides where the line goes.

The bar is only ever slid BACKWARDS along the ego centerline, from the
first conflict towards the car, and it stops at the first position where
the whole 2.5 m of it is outside every lane being yielded to and 30 cm
clear of the edge in front.

It is never placed a fixed distance in front of the conflict. That was
tried and it is wrong: on a left turn the car meets the centre divider at
a shallow angle, so a bar placed just short of the crossing still has a
corner inside the oncoming lane. Going backwards always works, because a
traffic lane is wider than 2.5 m everywhere, so far enough back the bar
always fits inside the lane it belongs to.

How far back that turns out to be depends on the angle, and that is as it
should be: a shallow crossing needs more room than a square one.
"""

from __future__ import annotations

import math
from typing import List, Optional, Sequence, Tuple

from . import geometry as geo
from .config import PipelineConfig, DEFAULT_CONFIG
from .model import Movement

Point = Tuple[float, float]


# ------------------------------------------------------------- helpers -----

def _heading_at(points: Sequence[Point], s: float, window: float = 2.0) -> float:
    """Local direction of travel at arc length s, in compass degrees."""
    total = geo.polyline_length(points)
    back = geo.point_at_distance(points, max(0.0, s - window))
    fwd = geo.point_at_distance(points, min(total, s + window))
    if geo.distance(back, fwd) < 1e-9:
        return geo.heading_at_start(points)
    return geo.bearing(back, fwd)


def crossbar(points: Sequence[Point], s: float, width: float) -> Tuple[Point, Point]:
    """The 2.5 m line across the lane at arc length s.

    Same construction as the manual tool: take the heading, turn 90 degrees
    each way, and step half the width along each.
    """
    centre = geo.point_at_distance(points, s)
    heading = _heading_at(points, s)
    half = width / 2.0
    left = math.radians(heading - 90.0)
    right = math.radians(heading + 90.0)
    return ((centre[0] + math.sin(left) * half, centre[1] + math.cos(left) * half),
            (centre[0] + math.sin(right) * half, centre[1] + math.cos(right) * half))


def gap_to(target: Sequence[Point], point: Point) -> float:
    """Shortest distance from a point to a polyline.

    The manual tool calls QgsGeometry.nearestPoint on the crossing lane and
    measures to it; this is the same number.
    """
    best = float("inf")
    for a, b in zip(target, target[1:]):
        seg = geo.distance(a, b)
        if seg == 0:
            continue
        t = (((point[0] - a[0]) * (b[0] - a[0]) + (point[1] - a[1]) * (b[1] - a[1]))
             / (seg * seg))
        t = max(0.0, min(1.0, t))
        proj = (a[0] + (b[0] - a[0]) * t, a[1] + (b[1] - a[1]) * t)
        best = min(best, geo.distance(proj, point))
    return best


def clip_around(points: Sequence[Point], centre: Point, radius: float
                ) -> List[Point]:
    """The piece of a polyline within `radius` of `centre`.

    The lane being yielded to usually also runs alongside the ego lane
    somewhere - think of a straight-through lane next to the left-turn lane
    that crosses it. Measuring to the whole polyline picks up that parallel
    stretch and the clearance reading becomes meaningless: sliding backwards
    appears to move the line CLOSER to the target, because a different part of
    it is now nearest.

    Only the stretch near the crossing matters, so everything else is cut off
    before the gaps are measured.
    """
    kept = [p for p in geo.densify(points, 0.5) if geo.distance(p, centre) <= radius]
    return kept if len(kept) >= 2 else list(points)


def contact_distance(ego: Sequence[Point], target: Sequence[Point]) -> Optional[float]:
    """Arc length along ego where it first meets (or comes closest to) target."""
    s, _, _ = crossing(ego, target)
    return s


def crossing(ego: Sequence[Point], target: Sequence[Point]
             ) -> Tuple[Optional[float], Optional[Point], bool]:
    """Where the ego path meets the target: (arc length, point, is_a_real_crossing).

    A real crossing is a point the car drives through, so the distance to it
    is a distance along the road. A nearest approach is not: two lanes running
    side by side are "nearest" everywhere at once, and the arc length that
    comes back from such a pair says nothing. The caller is told which it got
    so it can treat the second kind with suspicion.
    """
    hits = geo.polyline_intersections(ego, target)
    if hits:
        best = min(hits, key=lambda h: geo.distance_along(ego, h))
        return geo.distance_along(ego, best), best, True
    best_s, best_d = None, float("inf")
    for s in [i * 0.25 for i in range(int(geo.polyline_length(ego) / 0.25) + 1)]:
        d = gap_to(target, geo.point_at_distance(ego, s))
        if d < best_d:
            best_d, best_s = d, s
    if best_s is None:
        return None, None, False
    return best_s, geo.point_at_distance(ego, best_s), False



def border_prefix(way_id, cfg) -> Optional[str]:
    """The lower of a centerline's two border way_ids, read off its own id.

    The map builder makes a centerline's way_id from the two boundary lines
    that flank it:

        centerline_id = int(f"{min(left_border, right_border)}12")

    so 10012 was built from border 100, 20012 from 200, 70012 from 700. The
    trailing "12" is a marker, not data. Reading it back means the border does
    not have to be hunted for by proximity, which is what kept picking a line
    on the far side of the junction.
    """
    digits = "".join(ch for ch in str(way_id) if ch.isdigit())
    suffix = cfg.wait_lines.centerline_id_suffix
    if len(digits) <= len(suffix) or not digits.endswith(suffix):
        return None
    return digits[:-len(suffix)]


def flanking_borders(target: Movement, records, cfg) -> List[Tuple[List[Point], str]]:
    """The two boundary lines of the lane being yielded to.

    Found by way_id, not by distance: one of them must carry the way_id named
    inside the centerline's own id. The second is the nearest remaining
    boundary of the same road. Anything that fails that check is not treated
    as this lane's border at all.
    """
    s = cfg.schema
    prefix = border_prefix(target.way_id, cfg)
    if prefix is None:
        return []

    same_road, named = [], []
    for rec in records or []:
        attrs = rec.get("attributes", {})
        if str(attrs.get(s.lane_type) or "").strip().lower() not in s.road_border_values:
            continue
        geom = rec.get("geometry") or []
        if len(geom) < 2:
            continue
        if str(attrs.get(s.road_id)) != str(target.road_id):
            continue
        way = "".join(ch for ch in str(attrs.get(s.way_id) or "") if ch.isdigit())
        same_road.append((geom, way))
        if way == prefix:
            named.append((geom, way))
    if not named:
        return []

    # The partner border is the nearest other boundary of the same road.
    others = [(min(gap_to(g, p) for p in target.geometry[::max(1, len(target.geometry)//8)]), g, way)
              for g, way in same_road if way != prefix]
    others.sort(key=lambda item: item[0])
    out = [named[0]]
    if others:
        out.append((others[0][1], others[0][2]))
    return out


def target_border(target: Movement, contact_pt: Point, records, cfg,
                  ego: Sequence[Point] = ()) -> Tuple[Optional[List[Point]], str]:
    """The edge of the lane being yielded to, on the side the ego arrives from.

    A car stops before the EDGE of the lane crossing in front, not before its
    centerline. The two edges are identified from the centerline's way_id
    (see flanking_borders); of those two, the one the ego path reaches first
    is the one it must stop at.
    """
    w = cfg.wait_lines
    candidates = flanking_borders(target, records, cfg)
    if not candidates:
        return None, "no border identified from way_id"

    reachable = []
    for geom, way in candidates:
        # Clip around the place the EGO MEETS THIS BORDER, not around where
        # it meets the lane's centerline. On a left turn the car crosses the
        # near border several metres before it reaches the centerline, and on
        # a wide junction that is further than contact_window: centring the
        # clip on the centerline then cut away the very stretch of border the
        # car drives through, and the planner measured to the stub's cut end.
        s_b, pt_b, exact = (crossing(ego, geom) if len(ego) >= 2
                            else (None, None, False))
        centre = pt_b if exact else contact_pt
        near = clip_around(geom, centre, w.contact_window)
        reach, _, hit = (crossing(ego, near) if len(ego) >= 2
                         else (None, None, False))
        if reach is None:
            reach = gap_to(near, contact_pt)
        # A border the car really drives across beats one it merely runs
        # alongside, however near that one happens to be.
        reachable.append((0 if hit else 1, reach, near, way))
    reachable.sort(key=lambda item: (item[0], item[1]))
    return reachable[0][2], f"border {reachable[0][3]}"



def segment_clears(a: Point, b: Point, obstacle: Sequence[Point]
                   ) -> Tuple[bool, float]:
    """Does the whole wait line stay clear of the obstacle, and by how much?

    Returns (crosses, gap). `gap` is the smallest distance between ANY point
    of the 2.5 m line and the obstacle, not just the two end nodes: an angled
    line can have its middle nearer than either end, and checking only the
    ends is how a line ends up lying across the border it was meant to stop
    short of.
    """
    if geo.polyline_intersections([a, b], obstacle):
        return True, 0.0
    gap = min(gap_to(obstacle, p) for p in geo.densify([a, b], 0.1))
    # The obstacle's own vertices may be nearer to the line than any sampled
    # point is to the obstacle, so measure that way round too.
    for q in obstacle:
        gap = min(gap, gap_to([a, b], q))
    return False, gap


def meeting_angle(ego: Sequence[Point], s: float,
                  obstacle: Sequence[Point], at: Point) -> float:
    """Angle in degrees between the lane and the edge where they meet, 0-90."""
    lane = _heading_at(ego, s)
    nearest = min(range(len(obstacle) - 1),
                  key=lambda i: gap_to([obstacle[i], obstacle[i + 1]], at))
    edge = geo.bearing(obstacle[nearest], obstacle[nearest + 1])
    diff = abs(geo.normalise_angle(edge - lane)) % 180.0
    return min(diff, 180.0 - diff)


def stop_object(target: Movement, ego: Sequence[Point], records, cfg
                ) -> Tuple[Optional[List[Point]], str, str]:
    """What the car must stop short of for this target.

    For a pedestrian or cycle crossing that is the marking itself. For a lane
    it is that lane's near road border - a car stops before the edge of the
    lane, not before its centre line.
    """
    w = cfg.wait_lines
    label = (str(target.road_id) if target.is_vru
             else f"{target.road_id}/{target.way_id}")
    if target.is_vru:
        return list(target.geometry), label, "crossing"

    contact_s = contact_distance(ego, target.geometry)
    if contact_s is None:
        return None, label, "no contact"
    contact_pt = geo.point_at_distance(ego, contact_s)
    border, how = target_border(target, contact_pt, records, cfg, ego)
    if border is not None:
        return border, label, how
    return (clip_around(target.geometry, contact_pt, w.contact_window),
            label, "centerline (no border found)")


# ------------------------------------------------------------ placement ----

def upstream_lane(movement: Movement, upstream, cfg
                  ) -> Optional[dict]:
    """The centerline that feeds this movement - the lane before the split.

    An intersection lanelet can be too short to hold a wait line: the car is
    already on the conflict when the lanelet begins. The marking then belongs
    on the approach lane that runs into it, which is what a person would do
    by hand. This finds that lane by its end point meeting this lane's start.
    """
    if not upstream or len(movement.geometry) < 2:
        return None
    start = movement.geometry[0]
    tol = cfg.wait_lines.upstream_join_tolerance
    heading = geo.bearing(movement.geometry[0], movement.geometry[1])
    best = None
    for rec in upstream:
        pts = rec.get("geometry") or []
        if len(pts) < 2:
            continue
        if str((rec.get("attributes") or {}).get("fid")) == movement.feature_id:
            continue                       # never feed a lane into itself
        if geo.distance(pts[-1], start) <= tol:
            d, head = geo.distance(pts[-1], start), list(pts)
        elif geo.distance(pts[0], start) <= tol:
            d, head = geo.distance(pts[0], start), list(reversed(pts))
        else:
            continue
        # A lane that merely STARTS at the same point is the other branch of
        # the split, not the lane before it. Both touch this lane's start, so
        # the join point cannot tell them apart - the direction of travel
        # can: a feeder is already going our way as it arrives, a sibling is
        # heading off somewhere else.
        arrival = geo.bearing(head[-2], head[-1])
        if abs(geo.normalise_angle(arrival - heading)) > cfg.wait_lines.upstream_heading_deg:
            continue
        if best is None or d < best[0]:
            best = (d, rec, head)
    if best is None:
        return None
    _, rec, head = best
    return {"record": rec, "geometry": head,
            "length": geo.polyline_length(head)}


def plan_geometry(movement: Movement, targets: Sequence[Movement],
                  records=None, cfg: PipelineConfig = DEFAULT_CONFIG,
                  existing=None, diagnostic=False, upstream=None, **_ignored
                  ) -> Tuple[Optional[List[Point]], str]:
    """Place one wait line in front of the FIRST thing the car reaches.

    The car stops once, before whatever it meets first, whether that is a
    cycle lane, a pedestrian marking or another lane's border. So every
    target is turned into the thing that must not be entered, and the one
    reached first decides where the line goes. Sorting vehicles ahead of
    crossings - as this did before - puts the line past a cycle lane the car
    reaches first.

    The line must also stay wholly on the near side of that obstacle: the
    whole 2.5 m of it, not just its two end nodes.
    """
    w = cfg.wait_lines
    ego = movement.geometry
    if len(ego) < 2:
        return None, "ego centerline has no usable geometry"
    if not targets:
        return None, "nothing to yield to"

    # Give the slide the approach lane to run back into. An intersection
    # lanelet can be too short to hold the bar - the car is already on the
    # conflict where the lanelet begins - and then the marking belongs on the
    # lane before the split, which is what a person would do by hand.
    # Prepending costs nothing when the lanelet has room: every arc length
    # shifts by the same amount, so the ordering of the conflicts and the
    # position of the bar are unchanged.
    feeder = upstream_lane(movement, upstream, cfg)
    on_lane = None
    if feeder is not None:
        ego = list(feeder["geometry"][:-1]) + list(ego)
        on_lane = feeder

    # What must the car stop short of, for each thing it gives way to?
    obstacles = []
    for t in targets:
        geom, label, how = stop_object(t, ego, records, cfg)
        if geom is None or len(geom) < 2:
            continue
        reach, pt, exact = crossing(ego, geom)
        if reach is None:
            continue
        # A line the car passes within a vehicle's width of counts as met
        # even if the two polylines do not strictly intersect.
        if not exact and gap_to(geom, pt) <= cfg.geometry.conflict_clearance:
            exact = True
        obstacles.append((reach, geom, label, how, exact))
    if not obstacles:
        return None, "no contact point found with anything being yielded to"

    # The first one reached is the one the line goes in front of - but a thing
    # the car really drives into always comes before one it merely passes at a
    # distance. Without that, a border tens of metres away whose "nearest
    # approach" happens to fall early on the lane can win the ordering and the
    # bar is placed in front of something the car never meets.
    obstacles.sort(key=lambda item: (0 if item[4] else 1, item[0]))
    contact_s, obstacle, label, how, exact = obstacles[0]
    passed = [f"{o[2]} at {o[0]:.1f} m" + ("" if o[4] else " (not met)")
              for o in obstacles[1:]]

    lo, hi = w.clearance_min, w.clearance_max
    step = w.slide_step

    # Everything the bar must stay out of: for each lane being yielded to,
    # both of its borders and its own centre line. A lane's inside is the
    # strip between its borders, so a 2.5 m bar that crosses neither border
    # nor the centre line is outside the lane. Clipped to the stretch near
    # the junction, because a border a hundred metres up the road is not
    # what the car is stopping for.
    keep_out, strips = [], []
    for t in targets:
        pt = geo.point_at_distance(ego, contact_distance(ego, t.geometry) or 0.0)
        centre_line = clip_around(t.geometry, pt, w.border_search_radius)
        keep_out.append(centre_line)
        if t.is_vru:
            continue
        sides = [clip_around(g, pt, w.border_search_radius)
                 for g, _way in flanking_borders(t, records, cfg)]
        keep_out.extend(sides)
        if len(sides) == 2 and all(len(g) >= 2 for g in sides):
            strips.append((centre_line, sides[0], sides[1]))
    keep_out = [g for g in keep_out if len(g) >= 2]

    def in_strip(p: Point, centre_line, side_a, side_b) -> bool:
        """Is p between the two borders of that lane?

        Sum of the distances to both edges equals the width only between
        them; outside, it is larger. Crossing alone does not catch a bar
        that starts inside the lane and never reaches an edge.
        """
        if gap_to(centre_line, p) > w.border_search_radius:
            return False
        near_a = min(geo.densify(side_a, 0.5), key=lambda q: geo.distance(q, p))
        width = gap_to(side_b, near_a)
        return gap_to(side_a, p) + gap_to(side_b, p) <= width + 0.05

    def enters_a_yielded_lane(a: Point, b: Point) -> bool:
        if any(geo.polyline_intersections([a, b], g) for g in keep_out):
            return True
        samples = geo.densify([a, b], 0.25)
        return any(in_strip(p, *strip) for strip in strips for p in samples)

    # Is this edge something the lane drives INTO, or something it runs
    # ALONGSIDE and finally slips over?
    #
    # The 2.5 m bar must not be left lying across a crossing lane in front -
    # that guard is why the bar is slid back at all. But it only means
    # anything for an edge the lane meets at a decent angle. The edge a
    # left-turner finally crosses is the centre divider it has been driving
    # beside: the bar is 1.25 m each side of a lane centre that sits barely
    # more than that from the divider, so the bar OVERHANGS the divider for
    # metres before the conflict, no matter where it is put. Enforcing the
    # guard there drove the line 1.7-4.7 m back from the conflict in testing,
    # with the distance set by the turn radius rather than by the junction.
    angle = (meeting_angle(ego, contact_s, obstacle,
                           geo.point_at_distance(ego, contact_s))
             if len(obstacle) >= 2 else 90.0)

    # ONLY EVER GO BACKWARDS, and stop at the first position where the whole
    # 2.5 m bar is out of every lane being yielded to.
    #
    # The bar is never put a fixed distance in front of the conflict. That
    # was tried and it is wrong: on a left turn the bar meets the centre
    # divider at a shallow angle, so a bar placed just short of the crossing
    # still has a corner inside the oncoming lane. Sliding back is safe at
    # any junction because a traffic lane is always wider than the 2.5 m bar,
    # so far enough back the bar always fits inside the lane it belongs to.
    #
    # Two passes. The first wants the full 30 cm of daylight as well as being
    # out of the lane; the second settles for being out of the lane, which is
    # all that can be had where the ego lane is barely wider than the bar.
    steps = int(w.search_back / step) + 1

    def scan(require_clearance: bool):
        for i in range(steps):
            s = contact_s - i * step
            if s < 0:
                return None
            left, right = crossbar(ego, s, w.width)
            if enters_a_yielded_lane(left, right):
                continue
            crosses, gap = segment_clears(left, right, obstacle)
            if crosses:
                continue
            if require_clearance and gap < lo:
                continue
            return s, left, right, gap
        return None

    # No room to go backwards at all: the car is already on top of the thing
    # when the lane begins. The wait line belongs on the approach lane before
    # this one, so say so rather than dropping a bar on the conflict.
    cramped = contact_s < w.width / 2.0
    found = None if cramped else (scan(True) or scan(False))
    if found is not None:
        s, left, right, gap = found
        setback = contact_s - s
        note = (f"placed {setback:.2f} m back along the lane from {label} "
                f"{how} (meets it at {angle:.0f} deg); bar clear by "
                f"{gap * 100:.0f} cm and wholly outside every lane yielded to")
        if on_lane is not None and s < on_lane["length"]:
            a = on_lane["record"].get("attributes", {})
            who = (f"{a.get(cfg.schema.road_id)}_{a.get(cfg.schema.way_id)}")
            if isinstance(diagnostic, dict):
                diagnostic["placed_on"] = on_lane["record"]
            note += (f"; no room inside this lanelet, so the line sits on the "
                     f"approach lane {who} before the split")
        if gap < lo:
            note += (f"; only {gap * 100:.0f} cm of the {lo * 100:.0f} cm "
                     f"target - the ego lane is barely wider than the bar; "
                     f"REVIEW")
        if not exact:
            note += ("; WARNING the lane never actually crosses this edge, so "
                     "the position is a nearest-approach guess; REVIEW")
        if passed:
            note += f"; also yields to {', '.join(passed)}"
        if existing is not None:
            return _adopt(existing, [left, right], ego, w, label, gap, gap)
        return [left, right], note

    # Nothing back to the start of the lane got the bar out of the way.
    s = 0.0
    left, right = crossbar(ego, s, w.width)
    why = (f"the car meets it {contact_s * 100:.0f} cm into the lane, so the "
           f"wait line belongs on the approach lane before this one"
           if contact_s < w.width / 2.0
           else f"the 2.5 m bar still lies inside a lane being yielded to at "
                f"every position back to the start of this one")
    if existing is not None:
        return _adopt(existing, [left, right], ego, w, label, 0.0, 0.0)
    if w.place_best_effort:
        return [left, right], (f"BEST EFFORT at the start of the lane, in "
                               f"front of {label} {how}: {why}; REVIEW")
    return None, f"no position in front of {label} {how}: {why}; REVIEW"


def _adopt(existing, planned, ego, w, label, gl, gr):
    """Adopt an existing line only if it sits where the planner would put one.

    Comparing against the planned position, rather than re-running the
    clearance test, keeps one definition of "right place" in the code. A
    marking belonging to some other movement is far from it and is rejected.
    """
    a, b = existing[0], existing[-1]
    length = geo.distance(a, b)
    if abs(length - w.width) > w.existing_length_tolerance:
        return None, (f"existing line is {length:.2f} m, not {w.width:.2f} m; "
                      f"REVIEW, geometry unchanged")
    mid_e = ((a[0] + b[0]) / 2.0, (a[1] + b[1]) / 2.0)
    mid_p = ((planned[0][0] + planned[1][0]) / 2.0,
             (planned[0][1] + planned[1][1]) / 2.0)
    off = geo.distance(mid_e, mid_p)
    if off > w.existing_offset_tolerance:
        return None, (f"existing de341 is {off:.2f} m from where this movement's "
                      f"line belongs; REVIEW, geometry unchanged")
    skew = abs(geo.normalise_angle(
        geo.bearing(a, b) - geo.bearing(planned[0], planned[1])))
    skew = min(skew, 180.0 - skew)
    if skew > w.existing_angle_tolerance_deg:
        return None, "existing de341 not perpendicular; REVIEW, geometry unchanged"
    return list(existing), (f"validated existing, {off:.2f} m from the planned "
                            f"position; clearance {gl * 100:.0f}/{gr * 100:.0f} cm "
                            f"to {label}")
