# Yield Rules Pipeline — Motor Ai HD Lane Maps

**QGIS plugin · v3.6.0 · QGIS ≥ 3.22**

Fills in **`yield_to`** and draws the **de341 wait lines** for every
intersection in an HD lane map layer, following German traffic rules (StVO).

Pick a layer, press Run. The whole layer is processed in one go. No selection is needed.

---

## ⚠️ Scope: Splits are OUT OF SCOPE (for now)

**Lane splits are not supported in this release.** A split is a route cut into
several features inside the junction, or an approach lane that forks into
several intersection centerlines.

- The split-route code (`yield_pipeline/split_routes.py`,
  `yield_pipeline/selected_workflow.py`) is in the repository but **not
  connected** to the plugin. It is unfinished and kept for later.
- At junctions with splits, `yield_to` and wait lines may be incomplete or
  wrong.
- **Check split junctions by hand** after every run.

Do not rely on the plugin for splits until this note is removed.

---

## 1. How to use it

### Install

Copy the `yield_automation/` folder into your QGIS plugins folder, restart
QGIS, and enable **Yield Automation** in *Plugins → Manage and Install
Plugins*. Or zip the folder and use *Install from ZIP*.

| OS | Plugins folder |
|---|---|
| Windows | `%APPDATA%\QGIS\QGIS3\profiles\default\python\plugins\` |
| macOS | `~/Library/Application Support/QGIS/QGIS3/profiles/default/python/plugins/` |
| Linux | `~/.local/share/QGIS/QGIS3/profiles/default/python/plugins/` |

### Run

1. Click the **Yield Automation** toolbar button. It is also under *Plugins →
   Yield Automation*, and in *Processing Toolbox → Yield Automation → HD lane
   map → Populate yield_to (whole layer)*.
2. Fill in the dialog:

| Parameter | Meaning |
|---|---|
| HD lane map layer | The line layer to process |
| Starting FID for generated wait lines | `0` = next free FID |
| Starting re_id for generated wait lines | e.g. `re_1200` or `1200`. Blank = next free number |
| Generate de341 wait lines | On by default |

3. Press **Run**.

### What you get

**On the main layer, in an UNSAVED edit session:**

- `yield_to`: the lanes each centerline must give way to
- `traffic_rule`: the new wait line's `re_id` added
- the new **de341 wait lines** themselves, added as features

**Re-running is safe.** Wait lines from an earlier run are deleted and
replaced, and their old links are removed from `traffic_rule`, so each lane
ends up with one wait line however often you run.

**Two output layers**, for checking:

- **Wait lines**: a copy of the generated de341 lines
- **Missing information**: the data gaps found, one row per problem, with
  `junction_id`, `fid`, `road_id`, `way_id`, `missing`, `consequence` and
  `blocking`

### Edit mode

**Nothing is ever saved for you.** The main layer is left in edit mode with
the changes pending:

- **Save Layer Edits** keeps them
- **Roll Back** drops them

If the layer was already in edit mode, the changes go into that open session.

The run log lists junctions found, processed, blocked and failed, and how
many cells changed.

---

## 2. What the data must contain

The plugin finds every intersection itself, from `lane_morphology =
intersection`, and collects each junction's borders, signs and crossings.

| `lane_type` | Why |
|---|---|
| `centerline` | These get `yield_to` |
| `road` (borders) | The wait line is placed against the border of the lane you yield to |
| `regulatory_element` | Signs and lights. These decide priority |
| Pedestrian / cycle crossings | Included in `yield_to` |

**On every centerline:** `lane_type`, `lane_morphology` = `intersection`,
`road_id`, `way_id`, `traffic_rule`, and a LineString through the junction.

**On every sign or light:** `lane_type` = `regulatory_element`, `line_type` =
`traffic_sign` or `traffic_light`, `line_sub` (`de306`, `de205`, `de206`,
the arrow codes…), and `re_id` matching a centerline's `traffic_rule`.

Direction of travel comes from `way_id`, checked against the road borders.
Where that cannot be read, it falls back to the lane geometry.

The layer may be in degrees. The plugin works in the matching UTM zone
internally and writes back in the layer's own CRS.

### Data gate: junctions are reported, not guessed

A junction that cannot be answered honestly is **blocked**: nothing is
written for it, and the reason goes to *Missing information*. It blocks on:

| Problem | Blocking |
|---|---|
| `road_id`, `way_id`, `lane_type` or `lane_morphology` empty | Yes |
| `traffic_rule` names a `re_id` that is not in the layer | Yes |
| Sign or light with no DE number | Yes |
| Some lanes lit, others sign-controlled (mixed control) | Yes |
| Border named by the `way_id` missing | No — direction read from geometry |
| Lit junction, but this lane has no light | No — resolved by signs instead |

An empty `traffic_rule` never blocks: that is what a right-before-left
approach looks like.

Groups wider than 60 m are treated as two junctions chained together and
split apart.

---

## 3. The generated wait line

Taken from the manual tool (`wait_line.py`):

| | |
|---|---|
| Length | **2.5 m**, 1.25 m each side of the centerline |
| Angle | **90°** to the centerline |
| Measured to | the **first obstacle the car reaches**, whatever it is |
| Gap | **30–35 cm**, from the whole line, not just its ends |
| Never | crosses the thing it stops for |

**Which obstacle.** A car stops once, before whatever it meets first. Every
target is turned into the thing that must not be entered — a lane becomes its
near road border, a pedestrian or cycle crossing is itself — and the one the
car reaches first is where the line goes. The line is only ever slid
**backwards** along the centerline until it is clear.

**How the border is found.** Not by searching nearby lines. The map builder
makes a centerline's `way_id` from its two boundary lines:

```python
centerline_way_id = int(f"{min(left_border, right_border)}12")
```

so `10012` belongs to border `100` and `20212` to border `202`. That is read
back off the `way_id`.

**Short lanelets.** If an intersection lanelet is too short to hold a wait
line, the line goes on the approach lane that feeds it. That lane then also
carries the `yield_to` and the `re_id` link.

**Only lanes that give way get a line.** A lane that yields only to a
pedestrian or cycle crossing still gets one. A lane that yields to nothing
does not.

If no position meets the gap, the line is still placed at the closest spot
and flagged **REVIEW** in the log, with the measured numbers.

### Attributes written

Every column of the source layer is kept. Only these carry a value:

| Column | Value |
|---|---|
| `lane_type` | `regulatory_element` |
| `line_type` | `traffic_sign` |
| `line_sub` | `de341` (no brackets) |
| `re_id` | next free number, or counting up from your starting re_id |
| `fid` | next free FID, or counting up from your starting FID |
| `yield_to` | same as the centerline it belongs to |
| `routing` | `no` |
| `related_centerline` | `road_id_way_id` of the centerline it was made for |

`related_centerline` is also how a re-run finds and replaces the lines it
made before.

---

## 4. `yield_to` format

```
road_id_way_id,road_id_way_id
```

for example `108_10012,110_10012`. Items are de-duplicated and sorted.

A **pedestrian or cycle crossing is written with its `road_id` alone**,
because a crossing has no lane number.

Only lanes this centerline **actually meets** are listed.

---

## 5. How it decides who yields

```
   Whole layer
            |
   0  FIND      every intersection from lane_morphology, one junction at a time
            |
   0b GATE      missing data?  -> report in Missing information, skip junction
            |
   1  READ      keep lane_type = centerline, lane_morphology = intersection
            |
   2  ARMS     group the lane ends by direction (any number of arms)
            |
   3  DIRECTION  from way_id, checked against the road borders
            |      each lane now has FROM arm -> TO arm, and left/straight/right
            |
   4  CONTROL   traffic_rule -> re_id -> line_sub
            |
            +--- traffic light? ---------> SIGNALISED
            +--- 306 / 301 / 205 / 206? --> SIGN CONTROLLED
            +--- 1002-xx plate? ---------> course of the priority road
            +--- nothing? ---------------> RIGHT BEFORE LEFT
            |
   5  MEET?    for every pair of lanes:
            |     CROSS  paths cross
            |     MERGE  they end in the same lane and actually touch
            |     NONE   they never meet  ->  NO YIELD, stop here
            |
   6  WHO GIVES WAY?   only for pairs that meet, first match wins:
            |     1. different light phase   -> nobody yields
            |     2. green arrow (controlled turn) -> nobody yields
            |     3. higher priority sign    -> the lower one yields
            |     4. other is on my RIGHT    -> I yield
            |     5. I turn left, other oncoming -> I yield
            |
   7  WRITE    yield_to + traffic_rule + de341 lines into the edit session
```

**Step 5 runs before step 6.** A car can be on your right and you still do not
give way, because your paths never meet. That is why four cars all turning
right yield to nobody.

**de341 is a road marking, not a priority sign.** Only 306 / 301 / 205 / 206
set priority. A junction with only de341 counts as right-before-left.

### Pedestrians and cycles

| Situation | Result |
|---|---|
| Straight along the priority road | Does not yield to crossings |
| Turning off the priority road | Yields to the crossing it turns into |
| On de205 / de206 | Yields to crossings whichever way it goes |
| Marked pedestrian crossing | **Always** yields (StVO §26), priority road or not |
| Bike lane at a sign-controlled junction | Takes the sign of the road it runs along |

### Traffic lights

| Situation | Result |
|---|---|
| Different signal phase | No yield — separated in time |
| **Green arrow** (controlled left or right) | **Yields to nobody, pedestrians included** |
| Normal green, turning | Yields to the crossing it turns into |
| Normal green, straight | Yields to nobody |
| Green-arrow plate (Grünpfeil) | Not a controlled phase |

A lane only counts as having a green arrow when a matching directional signal
is linked through its `traffic_rule`, and the arrow matches the turn it
actually makes. With no `signal_group` column, a two-phase cycle pairing
opposite arms is assumed.

---

## 6. Files

| File | What for |
|---|---|
| `yield_to_algorithm.py` | The Processing algorithm: the dialog and the writing to the layer |
| `plugin.py` / `provider.py` | Toolbar button, menu and Processing registration |
| `yield_pipeline/config.py` | Column names, sign codes, the 2.5 m / 30–35 cm numbers |
| `yield_pipeline/whole_layer.py` | Runs every junction in the layer |

Everything else in `yield_pipeline/` is the engine: discovery, extraction,
rules, conflicts, placement, wait lines, validation and writing. It is
pure Python and does not import QGIS, apart from `qgis_adapter.py`.

`split_routes.py` and `selected_workflow.py` are **not used**. See *Scope*
above.

---

## 7. Settings worth knowing

In `yield_pipeline/config.py`.

| Setting | Default | Meaning |
|---|---|---|
| `width` | `2.5` | Wait-line length in metres |
| `clearance_min` / `clearance_max` | `0.30` / `0.35` | Gap to the border |
| `place_best_effort` | `True` | Still place a line when the gap cannot be met, marked REVIEW |
| `contact_window` | `6.0` | Only this much of the target lane counts near the crossing |
| `junction_max_span` | `60.0` | Wider groups are split into two junctions |
| `merge_max_gap` | `0.25` | Two lanes only merge if their paths come this close |
| `assume_linked_arrow_clears_vru` | `True` | Green arrow holds the pedestrian lights |
| `pedestrian_crossings_override_priority` | `True` | Marked crossings beat the priority road |
| `block_mixed_light_and_sign` | `True` | Block junctions mixing lights and signs |
| `yield_sign` | `("205",)` | Only 306/301/205/206 set priority — de341 is a marking |
| `right_hand_traffic` | `True` | `False` for UK / Ireland / Japan |

---

## 8. Status

| Part | State |
|---|---|
| Whole-layer run as a QGIS plugin | Done |
| Lane direction of travel | Done |
| Right before left | Done |
| Yield / stop / priority signs | Done |
| Priority path sign (1002-xx) | Done |
| Traffic lights, controlled left / right | Done — mixed light + sign junctions are blocked |
| Pedestrian and cycle crossings | Done |
| Wait-line generation | Done — see REVIEW notes for angled crossings |
| Re-run replaces old wait lines | Done |
| Data gate / Missing information layer | Done |
| Writing `yield_to` and `traffic_rule` | Done — unsaved, for review |
| **Lane splits** | **Out of scope for now** |

---

## 9. Requirements

- QGIS 3.22 or later
- No extra Python packages for the plugin
- `shapely` is imported only inside `split_routes.py` and
  `selected_workflow.py`, which the plugin does not use (see *Scope*). It
  will be needed when split support is finished.
