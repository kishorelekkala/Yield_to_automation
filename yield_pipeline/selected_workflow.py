"""Shared QGIS workflow: selected intersection, no visible preview layers."""
from . import qgis_adapter as qa
from .split_routes import selected_lanes, evaluate_selected
from .wait_lines import plan_wait_lines, summarise_plan
from .writer import summarise
from .config import split_multi, vru_kind


def verify_selection(layer, lanes, cells, traffic_rules, cfg, carriers=None):
    """Reject foreign, unselected, or non-centerline edits before saving output.

    `carriers` are approach lanes, selected but outside the junction, that had
    to take a wait line because the intersection lanelet was too short to hold
    one. They are allowed in addition to the junction's own centerlines.
    """
    s=cfg.schema
    carriers=set(carriers or ())
    selected=set(layer.selectedFeatureIds())
    expected={f'{layer.id()}:{fid}' for fid in selected}
    core={str(f['attributes']['fid']) for f in lanes}
    allowed=core|carriers
    if not core or not allowed<=expected or set(cells)!=allowed or not set(traffic_rules)<=allowed:
        raise RuntimeError('Planned changes are not exactly confined to selected intersection centerlines')
    for field in (s.yield_to,s.traffic_rule):
        if layer.fields().indexFromName(field)<0:
            raise RuntimeError(f'Source field {field} missing; source schema will not be modified')
    for field,values in ((s.yield_to,cells),(s.traffic_rule,traffic_rules)):
        idx=layer.fields().indexFromName(field); limit=layer.fields()[idx].length()
        for key,value in values.items():
            if limit>0 and len(str(value))>limit:
                raise RuntimeError(f'{field} exceeds field length for {key}')
    for key in allowed:
        f=layer.getFeature(int(key.rsplit(':',1)[1]))
        if not f.isValid() or str(f[s.lane_type]).lower()!=s.centerline_value:
            raise RuntimeError(f'Selected centerline changed or missing: {key}')
        if key not in carriers and str(f[s.lane_morphology]).lower()!=s.intersection_value:
            raise RuntimeError(f'Selected centerline changed or missing: {key}')


def write_selected(layer,lanes,cells,traffic_rules,cfg,log=print,carriers=None):
    """Write yield_to and traffic_rule onto the selected centerlines.

    Works whether or not the layer is already in edit mode.

      * Layer NOT in edit mode - an edit session is opened, the values are
        written and committed, and the layer is left as it was found.
      * Layer ALREADY in edit mode - the values are added to the edit buffer
        that is already open and NOTHING is committed. Committing here would
        also save whatever else was pending, which is not this tool's to save.
        The changes appear straight away; press Save in QGIS to keep them,
        or Undo to drop them along with the rest.
    """
    verify_selection(layer,lanes,cells,traffic_rules,cfg,carriers)
    started_here=not layer.isEditable()
    if started_here and not layer.startEditing():
        raise RuntimeError('Could not start editing the layer')
    try:
        for field,values in ((cfg.schema.yield_to,cells),(cfg.schema.traffic_rule,traffic_rules)):
            idx=layer.fields().indexFromName(field)
            for key,value in values.items():
                fid=int(key.rsplit(':',1)[1]); old=layer.getFeature(fid)[field]
                if qa._cell_text(old)==qa._cell_text(value): continue
                # Explicitly disable QGIS default-value expressions on update.
                if not layer.changeAttributeValue(fid,idx,value,old,True):
                    raise RuntimeError(f'Cannot write {field} for {fid}')
            qa.verify_source_cells(layer,values,field)
        if started_here:
            qa.commit(layer)
            qa.verify_source_cells(layer,cells,cfg.schema.yield_to)
            qa.verify_source_cells(layer,traffic_rules,cfg.schema.traffic_rule)
        else:
            log('The layer was already in edit mode, so the changes are in the '
                'edit buffer and NOT saved. Press Save in QGIS to keep them.')
    except Exception:
        # Only undo what this function started. An edit session that was
        # already open belongs to the user and is left untouched.
        if started_here and layer.isEditable(): layer.rollBack()
        raise


def approach_lanes(features,cfg):
    """Every selected centerline, as a candidate to carry a wait line.

    A wait line belongs on the lane BEFORE the one it serves when that lane
    is too short to hold it. That previous lane is often outside the junction,
    but not always: where a route is split inside the junction the previous
    lane is another intersection lanelet, which is the 4012/10012 case - its
    lanelet begins right on the line it gives way to. Excluding intersection
    lanelets here left that case with nowhere to go. Which lane is actually
    the predecessor is decided by geometry, in placement.upstream_lane.
    """
    s=cfg.schema
    return [f for f in features if not vru_kind(f['attributes'],s)
            and str(f['attributes'].get(s.lane_type) or '').lower()==s.centerline_value]


def run_selected(layer,cfg,work_crs,regulatory=None,log=print):
    if layer.isEditable():
        log('Note: this layer is in edit mode. Changes will be added to the '
            'open edit session and left unsaved for you to review.')
    chosen=qa.collect_features([layer],True,work_crs)
    lanes=selected_lanes(chosen,cfg)
    if not lanes: raise RuntimeError('Select the centerlines of ONE intersection first.')
    s=cfg.schema
    regs=qa.collect_regulatory_elements(layer,cfg,work_crs)
    if regulatory is not None and regulatory.id()!=layer.id():
        regs=qa.merge_unique(regs,qa.collect_regulatory_elements(regulatory,cfg,work_crs))
    pending=qa.generated_regulatory_context(layer,cfg,work_crs)
    borders=qa.collect_lane_borders(layer,cfg,work_crs)
    vrus=qa.collect_vru_features(layer,cfg,work_crs)
    # Full-map VRU discovery; spatial filter based on actual selected paths.
    from shapely.geometry import LineString
    from shapely.ops import unary_union
    area=unary_union([LineString(f['geometry']) for f in lanes if len(f['geometry'])>=2])
    near_vrus=[f for f in vrus if len(f['geometry'])>=2 and area.distance(LineString(f['geometry']))<=cfg.geometry.conflict_clearance]
    wanted={r for f in lanes for r in split_multi(f['attributes'].get(s.traffic_rule),s.multi_value_separators)}
    linked=[f for f in regs+pending if str(f['attributes'].get(s.re_id)) in wanted]
    # Selected road borders can still supply original junction-centre context.
    context=[f for f in chosen if str(f['attributes'].get(s.lane_type) or '').lower() in s.road_border_values]
    features=qa.merge_unique(lanes,context,near_vrus,linked)
    result=evaluate_selected(features,cfg)
    log(summarise(result,cfg))
    _,owners=qa.collect_id_context(layer,cfg)
    allocator=qa.session_allocator(layer,cfg,[regulatory] if regulatory is not None else [])
    plan=plan_wait_lines(result,qa.merge_unique(regs,pending,borders),allocator,cfg,
                         global_owners=owners,upstream=approach_lanes(chosen,cfg))
    log(summarise_plan(plan))
    verify_selection(layer,lanes,plan.centerline_yield_to,plan.traffic_rule,cfg,
                     set(plan.upstream_carriers))
    saved=None
    if plan.new_lines:
        # Testing phase: put the generated wait lines straight onto the map as
        # their own layer so they can be looked at. The layer carries every
        # column of the source layer, with only lane_type, line_type,
        # line_sub, re_id, yield_to and routing filled in.
        saved=qa.add_review_layer(plan.new_lines,work_crs,cfg,layer)
        # Reserve IDs even if later source editing fails.
        qa.remember_allocator(layer,allocator)
        log(f'Created layer "{saved.name()}" with {saved.featureCount()} wait line(s).')
    else:
        log('No wait lines were generated - see the notes above for why.')
    try:
        write_selected(layer,lanes,plan.centerline_yield_to,plan.traffic_rule,cfg,log,
                       set(plan.upstream_carriers))
    except Exception as exc:
        if saved is not None:
            log('SOURCE WRITE FAILED: the wait-line layer was created but the '
                'centerlines were not updated. Do not merge that layer.')
        raise
    qa.remember_allocator(layer,allocator)
    log(f'Updated yield_to on {len(plan.centerline_yield_to)} selected centerline(s); '
        f'appended the wait-line re_id to traffic_rule on {len(plan.traffic_rule)}.')
    return result,plan,saved
