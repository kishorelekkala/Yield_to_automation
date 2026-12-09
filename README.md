# Yield Rules Pipeline — Motor Ai HD Lane Maps

Fills in **`yield_to`** and draws the **de341 wait lines** for T-junctions
(3 arms) and cross-junctions (4 arms), following German traffic rules.

Select an intersection in QGIS, press Run.

---

## 1. How to use it

1. QGIS → **Plugins → Python Console** (Ctrl+Alt+P)
2. Click **Show Editor**, open `scripts/run_in_console.py`
3. Set `PIPELINE_PATH` once — the folder containing `yield_pipeline`
4. **Select the centerlines of one intersection** on the canvas
5. Press **Run**

### What you get

**A new layer on the map** — `Wait lines HH:MM:SS` — holding the generated
de341 lines so you can look at them. It is in memory only: it disappears when
QGIS closes, and nothing is written to disk. Right-click → *Make Permanent*
to keep one.

**On the selected centerlines**, in the main layer:

- `yield_to` — the lanes this one must give way to
- `traffic_rule` — the new wait line's `re_id` appended

Nothing outside the selection is touched.

### Edit mode

You do not have to save or switch anything off before running.

- **Layer not in edit mode** — the values are written and saved for you.
- **Layer already in edit mode** — the values go into the edit session that is
  already open and are **left unsaved**. Press Save in QGIS to keep them, or
  Undo to drop them. Nothing is committed on your behalf, because that session
  may hold your own unsaved work.

---

## 2. What the data must contain

Select **all** of these at the intersection:

| Select | `lane_type` | Why |
|---|---|---|
| Centerlines | `centerline` | These get `yield_to` |
| Road borders | `road` | The wait line is placed against the border of the lane you yield to |
| Signs and lights | `regulatory_element` | These decide priority |

**On every centerline:** `lane_type`, `lane_morphology` = `intersection`,
`road_id`, `way_id`, `traffic_rule`, and a LineString through the junction.

**On every sign or light:** `lane_type` = `regulatory_element`, `line_type` =
`traffic_sign` or `traffic_light`, `line_sub` (`de306`, `de205`, `de206`,
`de341`, the arrow codes…), and `re_id` matching a centerline's
`traffic_rule`.

Direction of travel comes from `way_id`. Run the converter's
`correct_lane_direction` first, and make sure no road borders are missing —
it skips any lane whose two borders are not both present.

The layer may be in degrees; the tool reprojects to metres internally and does
not modify your layer.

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

Lane width and the ego lane's own borders play no part.

**Which obstacle.** A car stops once, before whatever it meets first. Every
target is turned into the thing that must not be entered — a lane becomes its
near road border, a pedestrian or cycle crossing is itself — and the one the
car reaches first is where the line goes. The others are listed in the note.

**How the border is found.** Not by searching nearby lines. The map builder
makes a centerline's `way_id` from its two boundary lines:

```python
centerline_way_id = int(f"{min(left_border, right_border)}12")
```

so `10012` belongs to border `100`, `20212` to border `202`. That is read back
off the `way_id`, the partner border is the nearest remaining boundary of the
same `road_id`, and of those two the one the car reaches first is the one it
stops at. A border that fails this check is not used at all.

At a square crossing both ends land in the window. At an angled crossing they
cannot — the far end is always further by the crossing angle — so the
**nearest** end is what has to be in 20–50 cm.

If no position works, the line is still placed at the closest spot and marked
**REVIEW** in the console, with the measured numbers. Nothing is hidden.

### Attributes written

Every column of the source layer is created on the output layer. Only these
carry a value:

| Column | Value |
|---|---|
| `lane_type` | `regulatory_element` |
| `line_type` | `traffic_sign` |
| `line_sub` | `de341` (no brackets) |
| `re_id` | next free number |
| `yield_to` | same as the centerline it belongs to |
| `routing` | `no` |
| `related_centerline` | `road_id_way_id` of the centerline it was made for |

---

## 4. `yield_to` format

```
road_id_way_id,road_id_way_id
```

for example `108_10012,110_10012`.

A **pedestrian or cycle crossing is written with its `road_id` alone**,
because a crossing has no lane number.

Only lanes this centerline **actually meets** are listed. Where a lane is
split into several segments, only the segment whose path really crosses or
merges with yours is included — the other segments are not.

---

## 5. How it decides who yields

```
   Select an intersection
            |
   1  READ      keep lane_type = centerline, lane_morphology = intersection
            |
   2  ARMS     group the lane ends by direction -> N / E / S / W
            |
   3  DIRECTION  from way_id, checked against the road borders
            |      each lane now has FROM arm -> TO arm, and left/straight/right
            |
   4  CONTROL   traffic_rule -> re_id -> line_sub
            |
            +--- traffic light? ------> SIGNALISED
            +--- 306 / 205 / 206? ----> SIGN CONTROLLED
            +--- nothing? ------------> RIGHT BEFORE LEFT
            |
   5  MEET?    for every pair of lanes:
            |     CROSS  paths cross
            |     MERGE  they end in the same lane
            |     NONE   they never meet  ->  NO YIELD, stop here
            |
   6  WHO GIVES WAY?   only for pairs that meet, first match wins:
            |     1. different light phase   -> nobody yields
            |     2. green arrow (controlled turn) -> nobody yields
            |     3. higher priority sign    -> the lower one yields
            |     4. other is on my RIGHT    -> I yield
            |     5. I turn left, other oncoming -> I yield
            |
   7  WRITE    yield_to + traffic_rule on the centerlines
            |  wait lines onto a new layer
```

**Step 5 runs before step 6.** A car can be on your right and you still do not
give way, because your paths never meet. That is why four cars all turning
right yield to nobody.

### Traffic lights

| Situation | Result |
|---|---|
| Different signal phase | No yield — separated in time |
| **Green arrow** (controlled left or right) | **Yields to nobody, pedestrians included** |
| Normal green, turning | Yields to the crossing it turns into |
| Normal green, straight | Yields to nobody |

The green-arrow rule comes from the reference animation
(`scripts/German Intersection Rules.html`). In the controlled-left step its
own signal data holds **every pedestrian light at red** while the arrow is
green. So a lane with a green arrow has the junction to itself.

A lane only counts as having a green arrow when a matching directional signal
is linked through its `traffic_rule`, and the arrow matches the turn it
actually makes.

---

## 6. Files

| File | What for |
|---|---|
| `scripts/run_in_console.py` | **The file you run.** |
| `yield_pipeline/config.py` | Column names, sign codes, the 2.5 m / 20–50 cm numbers. |

Everything else is the engine.

| Helper | What for |
|---|---|
| `scripts/run_geojson.py` | Run a junction from the GeoJSON with no QGIS — much faster for checking |
| `scripts/audit_all.py` | Run every junction in a file and list the problems |
| `tests/` | 43 checks against the rules in the animation |
| `scripts/German Intersection Rules.html` | The animation the rules come from |

---

## 7. Settings worth knowing

In `yield_pipeline/config.py`.

| Setting | Default | Meaning |
|---|---|---|
| `width` | `2.5` | Wait-line length in metres |
| `clearance_min` / `clearance_max` | `0.30` / `0.35` | Gap to the border |
| `place_best_effort` | `True` | Still place a line when the window cannot be met, marked REVIEW |
| `contact_window` | `6.0` | Only this much of the target lane counts near the crossing |
| `assume_linked_arrow_clears_vru` | `True` | Green arrow holds the pedestrian lights |
| `yield_sign` | `("205",)` | Only 306/301/205/206 set priority — de341 is a marking |
| `right_hand_traffic` | `True` | `False` for UK / Ireland / Japan |

---

## 8. Status

| Part | State |
|---|---|
| Lane direction of travel | Done |
| Right before left | Done |
| Yield / stop / priority signs | Done |
| Priority path sign (1002-xx) | Done, one plate per junction |
| Traffic lights, controlled left / right | Logic done, **untested on real data** — the sample map has no signalised junction |
| Wait-line generation | Done — see REVIEW notes for angled crossings |
| Writing `yield_to` and `traffic_rule` | Done |
| Cycle lanes | Reported and skipped |
| Animation visualisation | `scripts/German Intersection Rules.html` |
| Module in the Annotation & QC tool | Not started — runs from the QGIS console |

---

## 9. Requirements

- QGIS 3.x with the Python console
- `shapely` (`pip install shapely`) — used by the split-route joining
