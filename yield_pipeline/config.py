"""
Schema configuration for the HD-Map yield-to pipeline.

Every column name, delimiter and sign code the pipeline touches lives here, so
that only this file changes when the attribute table changes.

TUNED FOR THE REAL EXPORT - see the CHANGED notes below. The column names in
the export already match the defaults, so the edits here are about the shape
of the *values*, not the names.
"""

from dataclasses import dataclass, field
from typing import Dict, List


@dataclass
class SchemaConfig:
    """Names of the columns in the HD-Map attribute table.

    Confirmed present in the export:
        road_id, lane_type, line_type, line_sub, re_id, way_id,
        usage, one_way, lane_morphology, speed_limit, traffic_rule
    """

    # --- identity -------------------------------------------------------
    road_id: str = "road_id"
    way_id: str = "way_id"

    # --- classification -------------------------------------------------
    lane_type: str = "lane_type"
    lane_morphology: str = "lane_morphology"
    line_type: str = "line_type"
    line_sub: str = "line_sub"

    # --- linkage --------------------------------------------------------
    re_id: str = "re_id"
    traffic_rule: str = "traffic_rule"

    # --- output ---------------------------------------------------------
    yield_to: str = "yield_to"
    # Present on the source layer; a generated wait line carries "no".
    routing_field: str = "routing"
    # Added on generated wait lines so each one can be traced back to the
    # centerline it belongs to, as road_id_way_id.
    related_centerline_field: str = "related_centerline"

    # --- optional, used only when the column exists ----------------------
    # None of these are in the export yet. The pipeline infers each one from
    # the geometry instead, and keeps working. Point them at real columns if
    # they are ever added.
    #
    # NOTE: the export has `one_way`, which is NOT the same thing. `direction`
    # means "is this line drawn backwards relative to travel"; `one_way` means
    # "is this road single-direction". Do not wire one to the other.
    direction: str = "direction"          # "forward" / "backward"
    turn_intent: str = "turn_direction"   # "left" / "straight" / "right"
    lane_index: str = "lane_index"        # 0 = kerbside, increasing inward
    signal_group: str = "signal_group"    # phase id at signalised junctions

    # --- values ---------------------------------------------------------
    # Confirmed against the export: lane_type is 'centerline' or
    # 'regulatory_element'; lane_morphology is 'intersection'.
    centerline_value: str = "centerline"
    intersection_value: str = "intersection"
    regulatory_element_value: str = "regulatory_element"
    traffic_sign_value: str = "traffic_sign"
    traffic_light_value: str = "traffic_light"

    # CHANGED: lane_type='road' is in the export. These are the road borders /
    # road reference lines - the physical edges of the carriageway. They are
    # context, not manoeuvres: they never get a yield_to value of their own.
    # They are used to locate the junction centre, which makes arm detection
    # far steadier than relying on centerline endpoints alone.
    # The way_id assigner calls these the compatible boundary types: a road
    # segment can be bounded by road / cycle / road_cycle lines together.
    road_border_values: tuple = ("road", "road_border", "border", "roadedge",
                                 "lane_border", "cycle", "road_cycle")

    # CHANGED: widened, because the export's crossing lane_type is not yet
    # known. Add yours to whichever tuple fits; unknown lane_types are skipped
    # with a warning rather than silently ignored, so the log will name it.
    crosswalk_values: tuple = ("crosswalk", "pedestrian_crossing", "zebra",
                               "pedestrian", "walkway", "footpath",
                               "pedestrian_markings", "pedestrian_marking", "pedestrian marking")
    cycle_values: tuple = ("bicycle_crossing", "cycle_crossing", "bicycle",
                           "cycleway", "bike_crossing", "cycle", "cycle_lane",
                           "road_cycle", "cycle_road", "road cycle")

    # traffic_rule may hold several re_ids in one cell. Any of these
    # characters separates them. The export shows single values (re_975), but
    # a centerline governed by both a sign and a light will hold two.
    #
    # CHANGED: space removed from the separator list. The export writes codes
    # as '(de306)', but a human-entered '(DE 306)' would otherwise be split
    # into 'de' and '306' and never match. Commas are what the export uses.
    # Put the space back only if your re_ids turn out to be space-separated.
    multi_value_separators: str = ",;|"

    # CHANGED: QGIS NULLs sometimes arrive as the literal text "NULL" rather
    # than a real null (CSV exports, some providers). Treated as empty.
    null_values: tuple = ("null", "none", "nan", "", "na", "-")


def road_ids_with_centerlines(features, schema) -> set:
    """Road ids that carry a centerline of their own.

    A cycle or road_cycle line on such a road is that carriageway's kerb, not a
    path across it - the boundary happens to be shared with a cycle track,
    which is what the lane_type is recording. A cycle line on a road with no
    centerline is a facility in its own right and people ride on it.

    Measured: in TEST_100 every one of the 364 cycle/road_cycle lines sits on a
    road with a centerline, and treating them as crossings made 9882_10012
    "give way" to four kerb lines it merely drives over on the way out. In
    Berlin 110 of 113 road_cycle lines are kerbs but only 109 of 302 cycle
    lines are, so the split has to be per feature, not per layer.
    pedestrian_marking is never a kerb in any layer measured.
    """
    out = set()
    for feat in features:
        attrs = feat.get("attributes") or feat.get("properties") or {}
        value = attrs.get(schema.lane_type)
        if value is not None and str(value).strip().lower() == schema.centerline_value.lower():
            road = attrs.get(schema.road_id)
            if road is not None:
                out.add(str(road).strip())
    return out


def vru_kind(attributes, schema):
    """Recognise exact annotation tokens in all three classification fields."""
    tokens=set()
    for key in (schema.lane_type,schema.line_type,schema.line_sub):
        for token in split_multi(attributes.get(key),schema.multi_value_separators):
            tokens.add(_clean_token(token).lower().replace(' ','_').replace('-','_'))
    if tokens.intersection(v.replace(' ','_').replace('-','_') for v in schema.crosswalk_values):
        return 'pedestrian'
    if tokens.intersection(v.replace(' ','_').replace('-','_') for v in schema.cycle_values):
        return 'cycle'
    return None


@dataclass
class OutputConfig:
    """How the yield_to cell is written."""

    # Item format:  road_id''_way_id   e.g.  106_20012
    item_template: str = "{road_id}_{way_id}"
    # A pedestrian/cycle crossing is named by its road alone - it has no lane
    # number of its own, so no way_id is written for it.
    vru_item_template: str = "{road_id}"
    item_separator: str = ","
    quote_items: bool = False       # wrap each item in double quotes
    write_empty_as: str = ""       # what a non-yielding centerline gets
    deduplicate: bool = True       # never repeat the same id
    sort_items: bool = True        # stable, diff-friendly output


@dataclass
class SignCodes:
    """German sign codes as they appear in `line_sub`.

    The export writes them in parentheses: (de112), (de341). normalise_code()
    strips the brackets, so 'de306', '(de306)', 'DE 306' and '306' all match.
    """

    priority_road: tuple = ("306",)             # Vorfahrtstrasse
    priority_at_next: tuple = ("301",)          # Vorfahrt (single junction)
    stop_sign: tuple = ("206",)               # Halt. Vorfahrt gewaehren
    # --- traffic lights ---------------------------------------------------
    # A plain signal head. "redyellowgreen" is how the HD map spells it;
    # de201/de1000 are the sign-code equivalents.
    traffic_light: tuple = ("201", "1000", "redyellowgreen")

    # A directional signal: its own arrow head, so the turn runs in its own
    # phase with the conflicting traffic AND pedestrian lights held at red.
    # A movement only counts as controlled when one of these is linked
    # through its traffic_rule AND the arrow matches the turn it makes.
    light_left_controlled: tuple = ("arrowleftredyellowgreen",)
    light_right_controlled: tuple = ("arrowrightredyellowgreen",
                                     "arrowrightyellowgreen")

    # A bare green arrow plate (Gruenpfeil) is NOT a controlled phase - it
    # permits a right turn after stopping, so it establishes nothing.
    light_left_green: tuple = ("arrowleftgreen",)

    # ONLY the primary regulatory signs decide priority: 306, 205, 206 (and
    # 301). If none of those is present the junction is unsignalised and
    # right-before-left applies - that is the specification.
    #
    # de341 (Haifischzaehne, the shark-tooth give-way line painted on the
    # road) is NOT in this list on purpose. It is a road marking, not a
    # primary sign. Where a junction is really signed, the 205 sign is in the
    # data alongside it; where only 341 appears, the junction counts as
    # unsignalised. Adding "341" here would silently turn right-before-left
    # junctions into signed ones.
    yield_sign: tuple = ("205",)

    # DE 350 - Zebrastreifen. Marked pedestrian crossing. StVO 26 makes a
    # driver give way to people on it whatever sign their own arm carries, so
    # it is the one case the priority road does not clear.
    zebra_crossing: tuple = ("350", "293")

    # Codes with no priority meaning need no entry here. Anything that is not
    # listed above is simply not a priority instruction, so it leaves the arm
    # UNREGULATED and right-before-left applies. The export's (de112) -
    # Unebene Fahrbahn, uneven road - is handled that way: seen, ignored.

    # Zusatzzeichen 1002-xx: course of the priority road through the junction.
    supplementary_prefix: str = "1002"

    # 1002 variant -> the course of the priority road, READ FROM THE ARM THAT
    # CARRIES THE PLATE. The pictogram is the junction drawn from the driver's
    # seat on that approach, so:
    #
    #     back  = the arm the plate stands on   ("unten")
    #     front = the arm opposite it           ("oben")
    #     left  = the driver's left             ("links")
    #     right = the driver's right            ("rechts")
    #
    # A third entry, where there is one, is the stub arm of a T-junction
    # ("Einmündung"). One junction therefore shows FOUR different variants,
    # one per approach, all describing the same road - which is why a plate
    # can only be read against its own arm.
    plate_course: dict = field(default_factory=lambda: {
        # crossroads (an Kreuzungen)
        "1002-10": ("back", "left"),            # von unten nach links
        "1002-11": ("front", "left"),           # von oben  nach links
        "1002-20": ("back", "right"),           # von unten nach rechts
        "1002-21": ("front", "right"),          # von oben  nach rechts
        # T-junctions (an Einmündungen); third entry is the stub
        "1002-12": ("back", "left", "front"),
        "1002-13": ("back", "left", "right"),
        "1002-14": ("front", "left", "back"),
        "1002-22": ("back", "right", "front"),
        "1002-23": ("back", "right", "left"),
        "1002-24": ("front", "right", "back"),
    })

    # How far an arm may sit from dead ahead / 90 deg to either side and still
    # take that role in the pictogram. Junctions are rarely square.
    plate_role_tolerance_deg: float = 55.0

    # Superseded by plate_course: these fixed compass pairs only ever read the
    # sign correctly for a plate standing on the south approach.
    plate_variants: Dict[str, Dict[str, tuple]] = field(default_factory=lambda: {
        "1002-10": {"prio": ("S", "W"), "minors": ("N", "E")},
        "1002-11": {"prio": ("N", "W"), "minors": ("S", "E")},
        "1002-20": {"prio": ("S", "E"), "minors": ("N", "W")},
        "1002-21": {"prio": ("N", "E"), "minors": ("S", "W")},
        "1002-12": {"prio": ("S", "W"), "minors": ("N",)},
        "1002-13": {"prio": ("S", "W"), "minors": ("E",)},
        "1002-14": {"prio": ("N", "W"), "minors": ("S",)},
        "1002-22": {"prio": ("S", "E"), "minors": ("N",)},
        "1002-23": {"prio": ("S", "E"), "minors": ("W",)},
        "1002-24": {"prio": ("N", "E"), "minors": ("S",)},
    })


@dataclass
class GeometryConfig:
    """Tolerances for the geometric stage. Units = layer CRS units.

    These assume a PROJECTED CRS in metres (UTM / Gauss-Krueger). If the layer
    is in degrees the tolerances are meaningless - reproject first.
    """

    # Bearings within this many degrees are treated as the same arm.
    arm_cluster_tolerance_deg: float = 35.0

    # Most arms a junction may have. 0 = no limit, decided by the tolerance
    # above alone.
    #
    # This used to be 4, on the assumption that a junction has three or four
    # arms. It does not: V2 holds 70 eight-arm junctions, and the cap merged
    # real legs to hit the number. A merged arm carrying one DE 306 leg and
    # one DE 205 leg collapses to YIELD, which is why 10200_10012 (DE 306) was
    # made to give way to 10220_10012 (DE 205) by right-before-left, and why
    # movements came out entering and leaving the same arm.
    #
    # It was added for phantom arms named A5 and A6 on Geestland, whose real
    # cause was bearing distortion in EPSG:4326 - fixed since by working in
    # UTM. Measured after that fix, lifting the cap changes nothing at all on
    # Geestland and only touches junctions that genuinely have more legs.
    max_arms: int = 0

    # Follow a lanelet back through predecessors inside the junction to find
    # where its driver actually came from. Past a split the lanelet is a short
    # stub whose entry arm is only where its own line starts: at V2 junction
    # 302, 10202_10012 reads S->A6 STRAIGHT on its own and A7->A6 RIGHT once
    # joined to the lanelet feeding it.
    follow_predecessor_approach: bool = True

    # Classifying a movement's turn from its heading change.
    straight_max_deg: float = 45.0     # |delta| below this -> STRAIGHT
    uturn_min_deg: float = 150.0       # |delta| above this -> U_TURN

    # Relative-bearing windows, measured from the vehicle's approach heading
    # (positive = clockwise = to its right).
    right_window_deg: tuple = (40.0, 140.0)     # other arm is on my right
    ahead_max_deg: float = 45.0                 # |rel| below this -> oncoming

    # Two vertices closer than this count as the same point.
    point_snap: float = 0.25

    # Whole-layer discovery. A group of intersection lanelets spanning more
    # than this is two junctions chained through a shared endpoint, and gets
    # split rather than flagged - merging junctions is not acceptable. Measured
    # across four layers, no genuine junction exceeded 58 m.
    junction_max_span: float = 60.0

    # How far outside a junction's bounding box to look for crossings.
    vru_scope_margin: float = 25.0

    # A crossing closer than this to a shared exit is a merge, not a cross.
    merge_tail_tolerance: float = 3.0

    # Two movements leaving by the same lane only merge if their paths
    # actually meet. Sharing a destination is not enough: 88_30012 and
    # 86_40012 on LUP1 both leave by W#0 and never come closer than 3.06 m,
    # and the old 4.0 m window called that a merge and made one give way to
    # the other. Measured across four layers, 609 of 751 merges touch outright
    # and the rest sit mostly beyond 2 m, so the cut is clean.
    merge_max_gap: float = 0.25

    # Paths that never strictly cross but pass this close still conflict -
    # a vehicle has width. Raise it for coarsely drawn maps, lower it if the
    # log reports conflicts between movements that clearly never meet.
    # Zero: two centerlines yield only when they actually meet. A near-tangent
    # pass is not a conflict however close it runs - that was the rule that
    # kept producing yields between lanes which never touch. Raise it only if
    # a map is drawn so coarsely that real crossings miss each other.
    conflict_clearance: float = 0.0

    # Yield line placement: how far back from the first conflict point, and
    # half-width either side of the centerline.
    yield_line_setback: float = 2.0
    yield_line_half_width: float = 1.75

    # --- travel direction -------------------------------------------------
    # CHANGED. The old code assumed a centerline's FIRST vertex is where the
    # car starts, i.e. that every line is digitised in the direction of
    # travel. That assumption is false in the real export: two lanes of one
    # road carrying opposite traffic are both drawn from the same end, so both
    # were read as going the same way.
    #
    # With this on, the direction is taken from WHERE THE LANE SITS instead.
    # In right-hand traffic, looking outward from the junction along an arm,
    # the inbound lane is on the left and the outbound lane is on the right.
    # Drawing order stops mattering.
    #
    # Set False to go back to trusting the digitisation order.
    infer_travel_direction: bool = True

    # How far off the arm axis an endpoint must sit before its side is
    # believed. Below this the two lanes are too close to tell apart and the
    # line is reported as ambiguous rather than guessed at.
    lane_side_min_offset: float = 0.4

    # False for left-hand traffic (UK, IE, JP): the sides swap.
    right_hand_traffic: bool = True

    # --- the converter's own lane-numbering convention --------------------
    # The HD-map converter builds a centerline's way_id as
    #
    #     centerline_id = int(f"{min(left_border, right_border)}12")
    #
    # so borders 100 & 200 give 10012, and borders 300 & 200 give 20012. The
    # leading digits are therefore the border number, and the converter's
    # line_direction_logic() says which way a lane with that border travels:
    # the 100/400/500 series runs with increasing x, the 200/300/700/800
    # series runs with decreasing x.
    #
    # That is the data producer's own statement of direction, so it is trusted
    # ahead of anything inferred from geometry. The geometric lane-side rule
    # is kept as a cross-check and as the fallback for way_ids that do not
    # match the convention.
    # Which side of its lane the border named by the way_id sits on.
    # Derived from the scenario table in way_id_lane_assigner.py: each chain
    # is listed rightmost to leftmost in the frame of its first lane, and the
    # sign of a lane_number says whether that lane runs with that frame or
    # against it. All 23 scenarios agree, with no contradictions.
    #
    # This replaces the old forward/reverse prefix table, which read those
    # two families as map +x and -x - so the same lane changed direction when
    # the map was rotated, and gave no answer at all on a north-south road.
    named_border_side: dict = field(default_factory=lambda: {
        "100": "right", "101": "right", "102": "right", "103": "right",
        "400": "right", "401": "right", "402": "right", "403": "right",
        "404": "right",
        "300": "right",
        "800": "right", "801": "right", "802": "right", "803": "right",
        "200": "left", "201": "left", "202": "left", "203": "left",
        "204": "left",
        "700": "left",
    })

    use_way_id_convention: bool = True
    way_id_prefix_digits: int = 3
    way_id_forward_prefixes: tuple = (100, 101, 102, 103,
                                      400, 401, 402, 403, 404, 500)
    way_id_reverse_prefixes: tuple = (200, 201, 202, 203, 204,
                                      300, 600, 700, 800, 801, 802, 803)

    # The convention is expressed in x, so it only means something on a road
    # with a real east-west component. On a road running nearly due north the
    # x difference is noise. Below this ratio of |dx| to the line's length the
    # way_id rule stands aside and the lane-side geometry decides.
    way_id_min_dx_ratio: float = 0.15


@dataclass
class RuleConfig:
    """Switches for the rule engine."""

    # DE 206 (Stop) yields to the same traffic as DE 205; the difference is
    # the mandatory halt, which is not a yield_to relation.
    stop_equals_yield: bool = True

    # Opposing left turns pass front-to-front in Germany, so no relation
    # unless their geometries actually cross.
    opposing_lefts_conflict: bool = False

    # Advisory notes about the data - a re_id named but not selected, a lane
    # split whose join is unclear, an unrecognised lane_type. They say nothing
    # about whether the yield rules came out right, so they are off. Turn them
    # on when the map itself is being checked rather than the rules.
    data_quality_warnings: bool = False

    # Include pedestrian / cycle crossing lanelets in yield_to.
    include_vru_crossings: bool = True

    # A protected arrow holds its crossing at red (reference scenario 3).
    # Scenario 4's prose says the opposite for the same situation - set this
    # False for that reading.
    protected_clears_vru: bool = True  # legacy explicit protected flag

    # At an unsignalised junction, a driver going straight along the priority
    # road (DE 306 / DE 301, or the lane a DE 1002 plate draws the road
    # through) does not give way to people crossing an arm. Turning off it
    # they do, because they cut the crossing at an angle, and on DE 205 or
    # DE 206 they give way whichever way they go.
    #
    # A DE 350 Zebrastreifen on the lane overrides this: StVO 26 gives the
    # crossing to the pedestrian whatever the driver's own arm carries.
    priority_road_clears_straight_vru: bool = True

    # ... except for a marked pedestrian crossing, which a driver gives way to
    # whatever their own arm carries (StVO 26). Every pedestrian_marking counts
    # as one: in TEST_100 all 552 are identical - line_thin/solid, no re_id, no
    # traffic_rule - so nothing in the data separates a zebra from a plain
    # crossing, and the safe reading is that they all are. The priority-road
    # exemption therefore only clears standalone cycle facilities.
    pedestrian_crossings_override_priority: bool = True

    # At a sign-controlled junction a bike lane is judged like any other
    # stream: it carries the sign of the road it runs along. Not at a
    # signalised one - there the phase decides.
    bike_lanes_follow_the_ladder: bool = True

    # A junction where some lanes carry a traffic light and others carry a
    # priority sign instead is not one regime or the other, so it is reported
    # rather than answered.
    block_mixed_light_and_sign: bool = True
    # A linked directional arrow (controlled left / controlled right) runs in
    # its own phase with every conflicting pedestrian light held at red. The
    # reference animation states this outright: in the controlled-left step the
    # stage data is  peds: n/s/e/w all red  while the arrow is green. So a
    # movement on a green arrow yields to nobody, pedestrians included.
    assume_linked_arrow_clears_vru: bool = True
    # How far off parallel a crossing or cycle path may be and still count as
    # running beside a lane, when borrowing that lane's signal phase.
    vru_parallel_deg: float = 35.0

    # Signalised junctions: with no signal_group column, assume a two-phase
    # cycle pairing opposite arms.
    assume_two_phase_when_unknown: bool = True

    # Movements separated in time by the signal plan get no yield relation.
    phases_separate_in_time: bool = True


@dataclass
class WaitLineConfig:
    """MP-468 - wait lines: re_id, link to centerline, yield_to.

    A wait line is a regulatory element (lane_type=regulatory_element,
    line_type=traffic_sign) drawn as a line across the lane where the car
    waits. Its line_sub says which marking it is:

        de341  Wartelinie  - wait line (give way, right-before-left)
        de294  Haltlinie   - stop line (DE 206 stop sign, traffic lights)

    For every centerline that has to give way the pipeline
      1. finds its wait line - first one already named in traffic_rule,
         then one drawn near the start of the centerline,
      2. or creates one at the yield-line position, with a new re_id,
      3. appends the wait line's re_id to the centerline's traffic_rule,
      4. writes the centerline's yield_to onto the wait line.
    """

    enabled: bool = True
    # Generate independently of existing annotations; legacy matching opt-in.
    fresh_generation: bool = True

    # line_sub codes that mark a regulatory element as a wait line.
    codes: tuple = ("341",)

    # line_sub written on a NEW wait line. Stop line where the arm has a
    # stop sign or a light, wait line everywhere else.
    new_code: str = "de341"
    # Written literally into line_sub on a generated line, brackets included,
    # to match how the source map spells its codes.
    new_code_written: str = "de341"
    routing_value: str = "no"
    new_code_stop: str = "de294"  # legacy, never generated by planner
    width: float = 2.5
    clearance_min: float = 0.30
    clearance_max: float = 0.35
    slide_step: float = 0.025
    # When no slide position gives 20-50 cm at BOTH ends, still place the line
    # at the closest position found and flag it REVIEW, rather than producing
    # nothing. During testing seeing a flagged line beats seeing no line.
    place_best_effort: bool = True
    # Clearance is measured only to the stretch of the target lane within this
    # distance of the crossing point, so a parallel run of the same lane
    # elsewhere cannot be mistaken for the thing being yielded to.
    contact_window: float = 6.0
    # How far from the crossing point a road border may sit and still count as
    # the edge of the lane being yielded to.
    border_search_radius: float = 12.0
    # When an intersection lanelet is too short to hold a wait line, the
    # marking belongs on the approach lane that feeds it. Two lane ends this
    # close count as joined.
    upstream_join_tolerance: float = 1.0
    # A candidate feeder must already be travelling our way as it arrives,
    # within this many degrees. Without it the other branch of a split, which
    # touches the same point, gets picked and driven backwards.
    upstream_heading_deg: float = 60.0
    # The map builder appends this to min(border way_ids) to make a
    # centerline way_id: borders 100 and 200 -> centerline 10012.
    centerline_id_suffix: str = "12"
    # How far an EXISTING line may differ before it is rejected rather than
    # adopted as this movement's wait line.
    existing_length_tolerance: float = 0.75      # metres off the 2.5 m length
    existing_offset_tolerance: float = 2.0       # metres off this centerline
    existing_angle_tolerance_deg: float = 20.0   # degrees off square
    search_back: float = 12.0
    future_second_line_spacing: float = 8.0  # both along route and shortest separation
    enable_secondary: bool = False  # removed: downstream VRU second line
    secondary_vehicle_border_clearance: float = 5.0  # strict greater-than
    vehicle_length: float = 5.0
    border_min_width: float = 2.5
    border_max_width: float = 6.0
    left_border_field: str = "left_border"
    right_border_field: str = "right_border"
    # The export writes codes in brackets: (de341).
    line_sub_template: str = "({code})"

    # New re_ids continue the highest number already in the layer, e.g.
    # re_975 -> re_976. Prefix used when nothing in the layer has a number.
    re_id_prefix: str = "re_"

    # Matching an existing, unlinked wait line to a centerline (metres): the
    # wait line must come within match_radius of the first entry_window
    # metres of the centerline. Lanes are ~3.5 m apart, so keep this under
    # half a lane plus a little, or a neighbour's wait line gets picked.
    match_radius: float = 1.5
    entry_window: float = 10.0

    # A regulatory element shorter than this is a sign post, not a line.
    min_length: float = 1.0

    # Existing surveyed markings are NOT silently moved. The predicted
    # position is a 2D estimate; review geometry warnings first.
    geometry_warn_distance: float = 2.0
    auto_align_existing: bool = False
    max_auto_realign_distance: float = 3.0

    # Layer new wait lines go into (created if missing, reused if present).
    layer_name: str = "Wait lines"


@dataclass
class PipelineConfig:
    schema: SchemaConfig = field(default_factory=SchemaConfig)
    output: OutputConfig = field(default_factory=OutputConfig)
    signs: SignCodes = field(default_factory=SignCodes)
    geometry: GeometryConfig = field(default_factory=GeometryConfig)
    rules: RuleConfig = field(default_factory=RuleConfig)
    wait_lines: WaitLineConfig = field(default_factory=WaitLineConfig)


DEFAULT_CONFIG = PipelineConfig()


# CHANGED: the export writes sign codes wrapped in brackets - (de112), (de341).
# Brackets and quotes are now stripped along with spaces, underscores and
# dots, so every spelling below collapses to the same comparable string:
#
#     (de306)  ->  de306        DE 306   ->  de306
#     de_306   ->  de306        "306"    ->  306
#     (1002-10) -> 1002-10      de306-1  ->  de306-1
#
# Hyphens are deliberately NOT stripped: the 1002 plate variants need them.
_STRIP_CHARS = (" ", "_", ".", "(", ")", "[", "]", "{", "}", "<", ">", '"', "'")


def normalise_code(value: str) -> str:
    """'(DE 306)' -> 'de306'  so that sign codes compare reliably."""
    if value is None:
        return ""
    out = str(value).strip().lower()
    for ch in _STRIP_CHARS:
        out = out.replace(ch, "")
    return out


def _clean_token(token: str) -> str:
    """Strip whitespace and wrapping brackets/quotes from one value."""
    out = str(token).strip()
    while out and out[0] in "([{<\"'":
        out = out[1:].strip()
    while out and out[-1] in ")]}>\"'":
        out = out[:-1].strip()
    return out


def _is_null(token: str, null_values: tuple) -> bool:
    """CHANGED: the export writes empty cells as NULL and as (NULL).

    The brackets are stripped before the test, so both spellings - and
    '( NULL )' - are recognised as empty rather than read as a value.
    """
    return _clean_token(token).lower() in null_values


def split_multi(value, separators: str,
                null_values: tuple = SchemaConfig.null_values) -> List[str]:
    """Split a cell that may hold several values into a clean list."""
    if value is None:
        return []
    if isinstance(value, (list, tuple, set)):
        return [str(v).strip() for v in value if not _is_null(v, null_values)]
    text = str(value).strip()
    if _is_null(text, null_values):
        return []
    for sep in separators[1:]:
        text = text.replace(sep, separators[0])
    return [part.strip() for part in text.split(separators[0])
            if not _is_null(part, null_values)]
