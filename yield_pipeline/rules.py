"""
Epics 2-5 - the rule engine.

Every scenario in the reference set resolves through one ladder, applied to
each conflicting pair of movements:

    1. signals        - different phases      -> no relation (separated in time)
                      - protected arrow       -> no relation
                      - same phase, turning   -> left yields oncoming,
                                                 turns yield to open crossings
    2. signs          - lower priority class  -> yields
    3. equal class    - other arm is on my right              -> yields
                      - other is oncoming and I turn left     -> yields

The supplementary 1002-xx plate needs no branch of its own: it only decides
which arms are priority arms (handled in extract.py), after which the ladder
produces the bent-priority behaviour on its own - including a priority-arm
vehicle losing its protection against the other priority arm the moment it
leaves the course of the priority road.
"""

from __future__ import annotations

from typing import Dict, List, Optional, Sequence, Tuple

from . import geometry as geo
from .config import PipelineConfig, DEFAULT_CONFIG
from .conflicts import detect_conflicts
from .model import (Conflict, ConflictType, Junction, Movement, PipelineResult,
                    PriorityClass, Reason, TurnType, YieldRelation)


# ------------------------------------------------------- spatial helpers ----

def approach_heading(junction: Junction, arm_name: str) -> float:
    """Direction a vehicle entering from this arm is travelling."""
    return (junction.arm(arm_name).bearing_deg + 180.0) % 360.0


def relative_arm_angle(junction: Junction, ego_arm: str, other_arm: str) -> float:
    """Signed angle from the ego's heading to the other arm. + = to the right."""
    return geo.relative_bearing(approach_heading(junction, ego_arm),
                                junction.arm(other_arm).bearing_deg)


def is_on_my_right(junction: Junction, ego_arm: str, other_arm: str,
                   cfg: PipelineConfig) -> bool:
    """Is the other arm to my right - and not the arm I am facing?

    The oncoming cone wins the overlap. On a skewed junction an arm can fall
    inside both windows, and then right-before-left and left-yields-oncoming
    both fire on the same pair of movements - each side told to yield to the
    other, which is a deadlock rather than a rule. An arm straight ahead of me
    is the one I meet head-on, never one approaching from my side, so treating
    it as oncoming is the correct reading.
    """
    rel = relative_arm_angle(junction, ego_arm, other_arm)
    if abs(rel) <= cfg.geometry.ahead_max_deg:
        return False
    lo, hi = cfg.geometry.right_window_deg
    return lo <= rel <= hi


def is_oncoming(junction: Junction, ego_arm: str, other_arm: str,
                cfg: PipelineConfig) -> bool:
    """The other arm is the one straight ahead of the ego."""
    return abs(relative_arm_angle(junction, ego_arm, other_arm)) \
        <= cfg.geometry.ahead_max_deg


def arm_pairs(junction: Junction, cfg: PipelineConfig) -> Dict[str, Optional[str]]:
    """Pair each arm with the one facing it, reading the arms actually present.

    Every candidate pair inside the straight-ahead window, cheapest first, each
    arm used once - the same optimal assignment as `plate_roles` in extract.py.
    An arm with no partner left maps to None, which is the honest answer for a
    T-junction stub and for the odd arm of a five-leg junction.

    It used to return the first arm the dict happened to offer inside the
    window. On a skewed junction more than one arm falls inside it: at LUP1
    (E 59, N 337, S 143, W 283) arm S saw N at 14 deg and W at 40 deg, and
    whichever came first in the dict won. S paired with W while W paired with
    E, so S shared a phase with nobody and every movement from S was reported
    as "in a different phase" - including 503_10012, which then gave way to
    nothing at all.
    """
    pairs: List[Tuple[float, str, str]] = []
    names = list(junction.arms)
    for i, a in enumerate(names):
        for b in names[i + 1:]:
            off = abs(relative_arm_angle(junction, a, b))
            if off <= cfg.geometry.ahead_max_deg:
                pairs.append((off, a, b))
    pairs.sort()
    out: Dict[str, Optional[str]] = {name: None for name in names}
    for _off, a, b in pairs:
        if out[a] is None and out[b] is None:
            out[a], out[b] = b, a
    return out


def opposite_arm(junction: Junction, arm_name: str,
                 cfg: PipelineConfig) -> Optional[str]:
    """The arm facing this one, or None. See `arm_pairs`."""
    if arm_name not in junction.arms:
        return None
    return arm_pairs(junction, cfg)[arm_name]


# -------------------------------------------------------------- signals ----

def phase_of(junction: Junction, movement: Movement,
             cfg: PipelineConfig) -> Optional[str]:
    """Which signal phase a movement runs in."""
    if movement.signal_group:
        return movement.signal_group
    if movement.protected and movement.signal_source == "linked directional signal":
        return "protected:" + movement.feature_id
    if not cfg.rules.assume_two_phase_when_unknown:
        return None
    # Default two-phase plan: opposite arms run together.
    partner = opposite_arm(junction, movement.entry_arm, cfg)
    pair = sorted([movement.entry_arm, partner]) if partner else [movement.entry_arm]
    return "|".join(pair)


def phase_arms(junction: Junction, movement: Movement,
               cfg: PipelineConfig) -> set:
    """Which approach arms hold green at the same time as this movement."""
    phase = phase_of(junction, movement, cfg)
    if phase is None:
        return {movement.entry_arm}
    return {m.entry_arm for m in junction.movements
            if not m.is_vru and phase_of(junction, m, cfg) == phase}


def _axis(line) -> float:
    """Direction of a line, folded to 0-180 deg.

    Folded, because which end a crossing or cycle path was drawn from is not
    its direction of travel - these features are numbered like borders (300,
    700), carry no dot_path and have no pair of borders to apply the lane
    side rule to, so the digitised order says nothing. The axis survives that;
    the direction comes from the lane it is matched to.
    """
    return geo.bearing(line[0], line[-1]) % 180.0


def _axis_gap(a: float, b: float) -> float:
    d = abs(a - b) % 180.0
    return min(d, 180.0 - d)


def parallel_traffic(junction: Junction, cfg: PipelineConfig) -> Dict[str, Movement]:
    """Pair every crossing and cycle path with the traffic running beside it.

    A VRU line is green exactly when the vehicles parallel to it are green.
    That is one rule for both shapes this covers: a cycle path riding along a
    road shares that road's phase outright, and a crossing laid over an arm
    runs parallel to the CROSS road, so it shares that road's phase - which
    is the same thing as being red while its own arm has green.

    Matched by axis first, then by nearness. The nearest parallel lane is the
    one in the next carriageway over, so it also settles which way the path
    runs, which the feature itself cannot tell us.
    """
    vehicles = [m for m in junction.movements
                if not m.is_vru and len(m.geometry) >= 2
                and m.turn is TurnType.STRAIGHT]
    if not vehicles:
        return {}
    groups: Dict[str, List[Movement]] = {}
    for m in junction.movements:
        if m.is_vru and len(m.geometry) >= 2:
            groups.setdefault(m.road_id or m.feature_id, []).append(m)

    out: Dict[str, Movement] = {}
    for members in groups.values():
        # One facility, one answer: a cycle path is drawn as its two edges,
        # and they must not be matched to different roads.
        spine = max(members, key=lambda m: geo.polyline_length(m.geometry))
        axis = _axis(spine.geometry)
        mid = ((spine.geometry[0][0] + spine.geometry[-1][0]) / 2.0,
               (spine.geometry[0][1] + spine.geometry[-1][1]) / 2.0)
        # A movement that physically drives THROUGH this line cannot share its
        # phase - people and cars would be released onto the same asphalt. That
        # one test separates the two shapes this function covers without
        # needing to know which arm the line sits on, which on a skewed
        # junction is not reliable: at LUP1 the crossing laid over the E arm
        # was assigned arm S.
        #
        # It is what was missing. The E-arm crossing matched E->N, which is
        # axis-parallel to it only because the junction is skewed, and drives
        # straight through it. The crossing took the phase of the traffic
        # crossing it rather than the phase opposite, so W->E was told to give
        # way to it and S->E was not - exactly inverted.
        # Which shape is this? A line lying ACROSS its own arm is a crossing
        # over that arm, and the traffic using that arm is exactly the traffic
        # it must be held against - so none of it may lend a phase. A line
        # lying ALONG its arm is a cycle path riding beside the road and keeps
        # the nearest-parallel match.
        #
        # Measured on LUP1 J9: the crossing over the E arm has axis 147 deg
        # against arm E's 73 deg, so it crosses. Its nearest parallel candidate
        # was E->N - parallel only because the junction is skewed - which runs
        # 1.73 m ALONGSIDE the crossing without touching it, so the
        # intersection test below never fired and E->N won on distance at
        # 7.8 m against N->S at 15.8 m. The crossing then took the phase of the
        # road it crosses instead of the phase opposite, and S->E was told the
        # crossing was shut.
        own_arm = spine.entry_arm
        crosses_own_arm = (
            bool(own_arm) and own_arm in junction.arms
            and _axis_gap(axis, junction.arms[own_arm].bearing_deg % 180.0)
            > cfg.rules.vru_parallel_deg)

        near = [(min(geo.distance(mid, p) for p in v.geometry), v)
                for v in vehicles
                if _axis_gap(axis, _axis(v.geometry)) <= cfg.rules.vru_parallel_deg
                # Traffic that drives THROUGH the line cannot share its phase.
                and not geo.polyline_intersections(spine.geometry, v.geometry)
                and not (crosses_own_arm
                         and own_arm in (v.entry_arm, v.exit_arm))]
        if not near:
            continue
        near.sort(key=lambda item: item[0])
        for m in members:
            out[m.feature_id] = near[0][1]
    return out


def _bike_lane_ladder(ego, bike, junction, cfg):
    """(give_way, reason) for a vehicle meeting a bike lane, or None.

    Worked against the four bike lanes of V2 junction 21, where the arm a
    lane's LINE sits on and the arm its ROAD comes from differ every time:

      8217_10012 S->E  yields 8216_101   turns into arm E across it
      8217_10012 S->E  passes 8227_101   both DE 306, that road comes from W,
                                         which is on the left
      8223_10012 E->N  yields 8224_101   turns into arm N across it
      8224_10112 E->W  yields 8219_101   that road comes from N, on the right
      8224_10112 E->W  yields 8216_101   that road comes from S, which has
                                         DE 306
    """
    # Cutting across a bike lane lying on the arm being entered: the cyclist is
    # going straight along their own road and the driver is crossing them.
    if bike.entry_arm and bike.entry_arm == ego.exit_arm:
        return True, Reason.BIKE_LANE_CROSSED

    arm_name = bike.source_arm or bike.entry_arm
    if not arm_name or arm_name not in junction.arms:
        return None
    if arm_name == ego.entry_arm:
        # Same approach, but not queueing behind one another: a bike lane runs
        # ALONGSIDE the carriageway, so a driver turning off it cuts straight
        # across the cyclist continuing ahead (StVO 9(3)). Only a driver going
        # straight stays parallel and never crosses them.
        if ego.turn is not TurnType.STRAIGHT:
            return True, Reason.BIKE_LANE_CROSSED
        return False, Reason.NO_CONFLICT

    mine = int(junction.arm(ego.entry_arm).priority)
    theirs = int(junction.arm(arm_name).priority)
    if mine != theirs:
        if mine < theirs:
            return True, Reason.BIKE_LANE_HIGHER
        return False, Reason.BIKE_LANE_LOWER
    if is_on_my_right(junction, ego.entry_arm, arm_name, cfg):
        return True, Reason.BIKE_LANE_RIGHT
    return False, Reason.NO_CONFLICT


def crossing_is_open(junction: Junction, ego: Movement, crossing: Movement,
                     cfg: PipelineConfig) -> bool:
    """Is the pedestrian signal on that crossing's arm green while ego runs?

    In a German staged plan the crossing over an arm is held at red exactly
    while that arm's vehicles have green - otherwise people and cars would be
    released onto the same asphalt. So a crossing is open to pedestrians when
    its arm is NOT in the ego's phase. That is why a straight-through vehicle
    never waits (it only ever meets the crossings on its own two arms, both
    red) while a turner does (it leaves across an arm that is red for cars).
    """
    # Explicit simultaneous-green phase identifiers take precedence - either
    # from the map, or borrowed from the traffic this line runs beside.
    if ego.signal_source == "linked directional signal":
        return not cfg.rules.assume_linked_arrow_clears_vru
    if ego.signal_group and crossing.signal_group:
        return ego.signal_group == crossing.signal_group
    # Compare phases BEFORE giving up. A movement at a signalised junction
    # with no light of its own still runs in its arm's phase: it is not an
    # unsignalised movement that has to watch for everything. Bailing out
    # here first made straight traffic give way to every crossing in sight.
    if cfg.rules.assume_two_phase_when_unknown:
        ego_phase = phase_of(junction, ego, cfg)
        if ego_phase and crossing.signal_group:
            return ego_phase == crossing.signal_group
    if not cfg.rules.assume_two_phase_when_unknown:
        return True
    # A lane with no light of its own at a SIGNALISED junction still runs in
    # its arm's phase. Fall back to the arm the line sits on: right for a
    # crossing laid over an arm, wrong for a path riding along one, which is
    # why the match above is tried first.
    #
    # The bail-out below used to sit here instead. A lane with no linked light
    # then stopped being read as a signalised lane at all and gave way to every
    # crossing it touched - including the ones on its own two legs, which are
    # red the whole time it is moving. That is 1111_30012 at LUP1 giving way to
    # 1007. Berlin has 20 such mixed junctions out of 65, so this is the normal
    # case there, not an edge.
    if junction.signalised:
        return crossing.entry_arm not in phase_arms(junction, ego, cfg)
    # No lights anywhere: nothing to phase against, so everyone gives way.
    if ego.signal_control == "unknown" and not ego.signal_group:
        return True
    return crossing.entry_arm not in phase_arms(junction, ego, cfg)


# ----------------------------------------------------------- the ladder ----

def resolve(ego: Movement, other: Movement, conflict: Conflict,
            junction: Junction, cfg: PipelineConfig) -> Tuple[bool, Reason]:
    """Does `ego` give way to `other`? Returns (yields, reason)."""

    # --- 0. pedestrians and cyclists ---------------------------------
    if other.is_vru:
        if junction.signalised:
            # A green arrow clears the lot. The arrow is protected precisely
            # because every path it crosses is being held, so nothing else is
            # asked - no phase comparison, no crossing, no cycle path.
            #
            # This used to exclude "linked directional signal", which is the
            # one thing that makes a movement protected, so the branch could
            # never fire for the case it was written for. It then leaned on a
            # phase comparison further down, and once crossings started
            # borrowing a phase from the traffic beside them that comparison
            # began answering first - and an arrow was told to give way.
            if ego.protected and cfg.rules.protected_clears_vru:
                return False, Reason.SIGNAL_PROTECTED
            if not crossing_is_open(junction, ego, other, cfg):
                return False, Reason.SIGNAL_PHASE_SEPARATED
            return True, Reason.SIGNAL_TURN_VRU
        # No signals. The priority road clears a straight-through: a driver
        # holding DE 306 and going straight does not give way to people
        # crossing an arm. Turning off it they do - they cut the crossing at
        # an angle - and on DE 205 or DE 206 they give way whichever way they
        # go, because they have no claim to begin with.
        #
        # A DE 350 Zebrastreifen on the lane overrides all of it: StVO 26
        # gives the crossing to the pedestrian whatever the lane's own arm
        # carries. Berlin has 26 of them, linked from the centerline that must
        # give way.
        from .config import vru_kind
        # A marked pedestrian crossing outranks everything a driver can hold:
        # the priority road, the DE 1002 course, all of it (StVO 26).
        pedestrian = vru_kind(other.raw, cfg.schema) == "pedestrian"
        crossing_wins = ego.at_zebra_crossing or (
            cfg.rules.pedestrian_crossings_override_priority and pedestrian)

        # A bike lane is a traffic stream, not a hazard to be always avoided.
        # It carries the sign of the road it runs along, and the ordinary
        # ladder decides - higher class wins, equal class goes to
        # right-before-left, and cutting across one that is going straight
        # means waiting. Only at a sign-controlled junction: where there are
        # lights, the phase decides and this does not apply.
        if (cfg.rules.bike_lanes_follow_the_ladder and not pedestrian
                and not junction.signalised and not ego.on_priority_course):
            verdict = _bike_lane_ladder(ego, other, junction, cfg)
            if verdict is not None:
                return verdict

        if not crossing_wins:
            # A lane travelling the DE 1002 course carries the priority road
            # through the junction, so it passes first whichever way it turns -
            # including past a cycle lane crossing it perpendicular.
            if ego.on_priority_course:
                return False, Reason.PRIORITY_COURSE
            # Otherwise the priority road only clears a straight-through.
            # Turning off it, a driver cuts the crossing at an angle and gives
            # way; on DE 205 or DE 206 they give way whichever way they go.
            if (cfg.rules.priority_road_clears_straight_vru
                    and ego.turn is TurnType.STRAIGHT
                    and junction.arm(ego.entry_arm).priority
                    is PriorityClass.PRIORITY):
                return False, Reason.PRIORITY_ROAD_STRAIGHT
        return True, Reason.VRU_CROSSING
    if ego.is_vru:
        return False, Reason.NO_CONFLICT

    ego_arm = junction.arm(ego.entry_arm)
    other_arm = junction.arm(other.entry_arm)

    # --- 1. signal-controlled junction --------------------------------
    if junction.signalised:
        ego_phase = phase_of(junction, ego, cfg)
        other_phase = phase_of(junction, other, cfg)
        if (cfg.rules.phases_separate_in_time and ego_phase and other_phase
                and ego_phase != other_phase):
            return False, Reason.SIGNAL_PHASE_SEPARATED
        if ego.protected:
            return False, Reason.SIGNAL_PROTECTED
        if other.protected:
            # The protected movement holds the junction; anything still
            # running alongside it gives way.
            return True, Reason.SIGNAL_PROTECTED
        if (ego.turn is TurnType.LEFT
                and other.turn is not TurnType.LEFT
                and is_oncoming(junction, ego.entry_arm, other.entry_arm, cfg)):
            return True, Reason.SIGNAL_UNPROTECTED_LEFT
        return False, Reason.EQUAL_NO_RULE

    # --- 2. sign-controlled: compare priority classes -----------------
    # The 1002 plate is worth a point on top of the sign, and it is worth it
    # to the LANE, not to the whole approach: only the lane that travels the
    # drawn course carries the priority road. It counts between arms only -
    # a lane does not gain anything over its own neighbours on the same
    # approach just because it is the one that follows the road through.
    # The sign on the LANE wins over the sign on the arm. An arm need not be
    # one road: at V2 junction 302 all eight arms carry a DE 306 lane and a
    # DE 205 lane at once, and the arm's class comes out as whichever element
    # was read last. Reading the lane's own plate is what stops 10200_10012
    # (DE 306) giving way to 10220_10012 (DE 205).
    bump = ego.entry_arm != other.entry_arm
    ego_class = ego.own_priority if ego.own_priority is not None else ego_arm.priority
    other_class = (other.own_priority if other.own_priority is not None
                   else other_arm.priority)
    ego_rank = int(ego_class) + (bump and ego.on_priority_course)
    other_rank = int(other_class) + (bump and other.on_priority_course)
    if ego_rank != other_rank:
        if ego_rank < other_rank:
            return True, Reason.SIGN_LOWER_CLASS
        return False, Reason.SIGN_HIGHER_CLASS

    # --- 3. equal class: right-before-left, then left-yields-oncoming --
    if is_on_my_right(junction, ego.entry_arm, other.entry_arm, cfg):
        return True, Reason.RIGHT_BEFORE_LEFT

    if (ego.turn is TurnType.LEFT
            # Oncoming traffic going straight, and oncoming traffic turning
            # right - not oncoming traffic turning left. Two opposing left
            # turns pass each other and neither gives way (StVO 9(4)). This
            # used to give way to every oncoming movement whatever it did.
            and other.turn is not TurnType.LEFT
            and is_oncoming(junction, ego.entry_arm, other.entry_arm, cfg)):
        return True, Reason.LEFT_YIELDS_ONCOMING

    return False, Reason.EQUAL_NO_RULE


# ----------------------------------------------------------------- run -----

def evaluate(junction: Junction,
             cfg: PipelineConfig = DEFAULT_CONFIG) -> PipelineResult:
    """Run conflict detection and the rule ladder over a whole junction."""
    # Give every crossing and cycle path the phase of the traffic beside it,
    # before any rule asks what phase it is in. Only the arm it sits on was
    # available before, which is right for a crossing laid across an arm and
    # backwards for a path riding along one: straight traffic was told to
    # wait for a cycle lane held at red, and a permissive left was told the
    # oncoming cycle beside it was red when it was green.
    borrowed = parallel_traffic(junction, cfg) if junction.signalised else {}
    vru_phase_notes = []
    for m in junction.movements:
        if not m.is_vru or m.signal_group:
            continue                      # the map's own phase always wins
        mate = borrowed.get(m.feature_id)
        if mate is None:
            continue
        phase = phase_of(junction, mate, cfg)
        if not phase:
            continue
        m.signal_group = phase
        vru_phase_notes.append(
            f"{m.road_id}/{m.way_id} takes its phase from {mate.road_id}/"
            f"{mate.way_id} ({mate.key}) running alongside it")

    conflicts = detect_conflicts(junction.movements, cfg)

    relations: List[YieldRelation] = []
    decisions: List[Dict] = []

    for conflict in conflicts:
        for ego, other in ((conflict.a, conflict.b), (conflict.b, conflict.a)):
            yields, reason = resolve(ego, other, conflict, junction, cfg)
            decisions.append({
                "ego": ego.key,
                "ego_id": f"{ego.road_id}/{ego.way_id}",
                "other": other.key,
                "other_id": f"{other.road_id}/{other.way_id}",
                "conflict": conflict.kind.value,
                "yields": yields,
                "reason": reason.value,
                "ego_class": junction.arm(ego.entry_arm).priority.name
                             if not ego.is_vru else "VRU",
                "other_class": junction.arm(other.entry_arm).priority.name
                               if not other.is_vru else "VRU",
            })
            if yields:
                relations.append(YieldRelation(ego, other, conflict.kind, reason))

    yield_to: Dict[str, List[Movement]] = {m.feature_id: [] for m in junction.movements}
    for rel in relations:
        bucket = yield_to.setdefault(rel.ego.feature_id, [])
        if rel.other not in bucket:
            bucket.append(rel.other)

    warnings = list(junction.warnings)
    # A signalised crossing with no signal_group cannot be matched to a
    # vehicle phase, so which traffic has to wait for it is worked out from
    # which arm it sits on and a textbook two-phase plan. Say so: it is the
    # reason a straight-through movement can be told to give way to a
    # crossing that is in fact held at red.
    guessed = sorted({f"{m.road_id}/{m.way_id}" for m in junction.movements
                      if m.is_vru and not m.signal_group
                      and m.signal_control == "signalised"})
    if guessed and junction.signalised:
        warnings.append(
            "crossings " + ", ".join(guessed) + " have their own traffic "
            "light but no signal_group, so their phase is inferred from the "
            "arm they sit on; fill signal_group to decide it from the map")
    for m in junction.movements:
        if m.is_vru or not junction.signalised:
            continue
        if m.signal_control == "unknown" and cfg.rules.data_quality_warnings:
            warnings.append(f"{m.road_id}/{m.way_id}: signal control unknown ({m.signal_source}); review phase")
        if (m.signal_source == "linked directional signal" and not m.signal_group
                and cfg.rules.data_quality_warnings):
            warnings.append(f"{m.road_id}/{m.way_id}: directional phase inferred from linked arrow; pedestrian phase not established")
    warnings.extend(_sanity_checks(junction, relations))

    return PipelineResult(junction=junction, relations=relations,
                          yield_to=yield_to, decisions=decisions,
                          warnings=warnings)


def _sanity_checks(junction: Junction, relations: Sequence[YieldRelation]
                   ) -> List[str]:
    """Catch rule outcomes that cannot be right, so they surface in QGIS."""
    out: List[str] = []
    pairs = {(r.ego.feature_id, r.other.feature_id) for r in relations}

    # Mutual yield: both sides waiting for each other is a deadlock.
    for ego_id, other_id in pairs:
        if (other_id, ego_id) in pairs and ego_id < other_id:
            out.append(
                f"deadlock: {ego_id} and {other_id} are each set to yield to "
                f"the other - check the signs on their approaches")

    # A movement on the strongest class that still yields to a weaker one.
    for rel in relations:
        if rel.ego.is_vru or rel.other.is_vru:
            continue
        ego_c = junction.arm(rel.ego.entry_arm).priority
        other_c = junction.arm(rel.other.entry_arm).priority
        if ego_c > other_c:
            out.append(
                f"unexpected: {rel.ego.key} ({ego_c.name}) yields to "
                f"{rel.other.key} ({other_c.name}) - {rel.reason.value}")
    return out
