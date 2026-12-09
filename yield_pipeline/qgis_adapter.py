"""
QGIS bindings.

The rest of the package never imports qgis, so it stays unit-testable. This
module is the only place that knows about QgsFeature, QgsVectorLayer and the
editing session.
"""

from __future__ import annotations

from typing import Dict, Iterable, List, Optional, Sequence, Tuple

from .config import PipelineConfig, DEFAULT_CONFIG

Point = Tuple[float, float]


# ----------------------------------------------------------------- read -----

def metric_crs_for(layer):
    """Pick a projected CRS in metres for a layer that is in degrees.

    The whole rule engine works in metres: bearings, the 1 m conflict
    clearance, turn classification. In a geographic CRS (EPSG:4326) one degree
    of longitude is much shorter than one degree of latitude - at latitude 54
    the x axis is squashed by a factor of 1.69 - which rotates every bearing by
    up to 14 degrees. That is enough to merge two arms into one and to make
    every turn look straight.

    So: if the layer is already projected, use it unchanged. If it is in
    degrees, pick the UTM zone its centre falls in.
    """
    from qgis.core import QgsCoordinateReferenceSystem

    crs = layer.crs()
    if not crs.isGeographic():
        return crs, False

    extent = layer.extent()
    lon = (extent.xMinimum() + extent.xMaximum()) / 2.0
    lat = (extent.yMinimum() + extent.yMaximum()) / 2.0
    zone = int((lon + 180.0) / 6.0) + 1
    epsg = (32600 if lat >= 0 else 32700) + zone
    return QgsCoordinateReferenceSystem(f"EPSG:{epsg}"), True


def make_transform(layer, target_crs):
    """QgsCoordinateTransform from the layer to the working CRS, or None."""
    from qgis.core import QgsCoordinateTransform, QgsProject

    if target_crs is None or target_crs == layer.crs():
        return None
    return QgsCoordinateTransform(layer.crs(), target_crs, QgsProject.instance())


def geometry_to_points(geom, transform=None) -> List[Point]:
    """QgsGeometry -> list of (x, y). Takes the longest part of a multipart.

    If `transform` is given the geometry is reprojected first, so the rest of
    the pipeline always sees metres.
    """
    if geom is None or geom.isEmpty():
        return []
    if transform is not None:
        geom = QgsGeometryHelper.transformed(geom, transform)
        if geom is None:
            return []
    try:
        if geom.isMultipart():
            parts = geom.asMultiPolyline()
            if not parts:
                return []
            part = max(parts, key=len)
        else:
            part = geom.asPolyline()
    except Exception:                                   # noqa: BLE001
        return []
    return [(p.x(), p.y()) for p in part]


class QgsGeometryHelper:
    """Small wrapper so the transform failure mode is explicit."""

    @staticmethod
    def transformed(geom, transform):
        from qgis.core import QgsGeometry
        clone = QgsGeometry(geom)
        if clone.transform(transform) != 0:
            return None
        return clone


def feature_to_dict(feature, field_names: Sequence[str], transform=None) -> dict:
    attributes = {}
    for name in field_names:
        try:
            value = feature[name]
        except KeyError:
            continue
        # QGIS NULL compares equal to None through this guard
        attributes[name] = None if (value is None or repr(value) == "NULL") else value
    attributes["__map_fid"] = attributes.get("fid")
    attributes["fid"] = feature.id()
    return {"attributes": attributes,
            "geometry": geometry_to_points(feature.geometry(), transform)}


def features_from_layer(layer, selected_only: bool = True,
                        transform=None) -> List[dict]:
    """Pull the selection (or the whole layer) out as plain dicts."""
    names = [f.name() for f in layer.fields()]
    source = layer.selectedFeatures() if selected_only else layer.getFeatures()
    out = []
    for feature in source:
        record = feature_to_dict(feature, names, transform)
        record["attributes"]["__layer_id"] = layer.id()
        out.append(record)
    return out


def collect_features(layers: Iterable, selected_only: bool = True,
                     target_crs=None) -> List[dict]:
    """Gather several layers into one feature list, reprojected to metres.

    Feature ids are only unique within a layer, so they are namespaced here.
    """
    out: List[dict] = []
    for layer in layers:
        if layer is None:
            continue
        transform = make_transform(layer, target_crs)
        for record in features_from_layer(layer, selected_only, transform):
            record["attributes"]["fid"] = (
                f"{layer.id()}:{record['attributes']['fid']}")
            out.append(record)
    return out


def collect_regulatory_elements(layer, cfg, target_crs=None) -> List[dict]:
    """Every regulatory element on the LAYER, not just the selection.

    A sign or light is a small feature that often sits outside the box the
    user drags round the junction, so requiring it to be selected is a trap:
    the centerline names an re_id, the element is not in the selection, and
    the arm silently drops to UNREGULATED. Scanning the whole layer for them
    costs one pass and removes the failure mode entirely.
    """
    from qgis.core import QgsFeatureRequest

    field = cfg.schema.lane_type
    if layer.fields().indexFromName(field) < 0:
        return []

    want = cfg.schema.regulatory_element_value.replace("'", "''")
    request = QgsFeatureRequest().setFilterExpression(
        f'lower("{field}") = \'{want.lower()}\'')
    names = [f.name() for f in layer.fields()]
    transform = make_transform(layer, target_crs)

    out = []
    for feature in layer.getFeatures(request):
        record = feature_to_dict(feature, names, transform)
        record["attributes"]["fid"] = f"{layer.id()}:{record['attributes']['fid']}"
        record["attributes"]["__layer_id"] = layer.id()
        out.append(record)
    return out


def legacy_wait_candidates(source_records, pending_records, cfg):
    """Keep old temporary records only when they have no master-map counterpart."""
    s=cfg.schema
    source_ids={str(f['attributes'].get(s.re_id) or '') for f in source_records}
    result=[]
    for f in pending_records:
        a=f['attributes']; rid=str(a.get(s.re_id) or '')
        if rid and rid not in source_ids:
            record={'attributes':dict(a, __legacy_review=True),'geometry':f.get('geometry',[])}
            result.append(record)
    return result


def collect_id_context(layer, cfg):
    """All regulatory IDs and all centerline references, including outside selection."""
    from .config import split_multi
    s=cfg.schema
    names={f.name() for f in layer.fields()}
    ids=set(); refs={}
    for f in layer.getFeatures():
        if s.re_id in names:
            ids.update(split_multi(f[s.re_id],s.multi_value_separators))
        if s.traffic_rule in names and s.lane_type in names and str(f[s.lane_type]).strip().lower()==s.centerline_value:
            fid=f'{layer.id()}:{f.id()}'
            for rid in split_multi(f[s.traffic_rule],s.multi_value_separators):
                ids.add(rid)
                refs.setdefault(rid,set()).add(fid)
    return ids,refs


def collect_lane_borders(layer, cfg, target_crs=None):
    """Full-map border lookup; never limit to manually selected features."""
    from qgis.core import QgsFeatureRequest
    field=cfg.schema.lane_type
    if layer.fields().indexFromName(field)<0: return []
    values=','.join("'"+x.replace("'","''")+"'" for x in cfg.schema.road_border_values)
    req=QgsFeatureRequest().setFilterExpression(f'lower(trim("{field}")) IN ({values})')
    names=[f.name() for f in layer.fields()]
    transform=make_transform(layer,target_crs)
    out=[]
    for feat in layer.getFeatures(req):
        record=feature_to_dict(feat,names,transform)
        record['attributes']['fid']=f"{layer.id()}:{record['attributes']['fid']}"
        record['attributes']['__layer_id']=layer.id()
        out.append(record)
    return out


def collect_vru_features(layer, cfg: PipelineConfig = DEFAULT_CONFIG,
                         target_crs=None) -> List[dict]:
    """Search the WHOLE map, not just selected features, for VRU markings.

    In particular, both pedestrian_marking (singular, HD map) and
    pedestrian_markings (legacy) are included. Geometry is reprojected to
    the engine's working CRS. Spatial filtering happens per junction.
    """
    s = cfg.schema
    from .config import vru_kind
    transform = make_transform(layer, target_crs)
    names = [f.name() for f in layer.fields()]
    out = []
    for feature in layer.getFeatures():
        if not vru_kind({field:feature[field] for field in
                         (s.lane_type,s.line_type,s.line_sub) if field in names},s):
            continue
        record = feature_to_dict(feature, names, transform)
        record["attributes"]["fid"] = f"{layer.id()}:{record['attributes']['fid']}"
        record["attributes"]["__layer_id"] = layer.id()
        out.append(record)
    return out


def merge_unique(*feature_lists) -> List[dict]:
    """Concatenate feature lists, keeping the first copy of each fid."""
    seen, out = set(), []
    for features in feature_lists:
        for record in features:
            fid = record["attributes"].get("fid")
            if fid in seen:
                continue
            seen.add(fid)
            out.append(record)
    return out


# ---------------------------------------------------------------- write -----

def ensure_field(layer, name: str, length: int = 2000) -> bool:
    """Add the yield_to field if the layer has not got one. Returns True if added."""
    from qgis.core import QgsField
    from qgis.PyQt.QtCore import QVariant

    if layer.fields().indexFromName(name) >= 0:
        return False
    layer.startEditing()
    layer.addAttribute(QgsField(name, QVariant.String, len=length))
    layer.updateFields()
    return True


def write_yield_to(layer, cells: Dict[str, str],
                   cfg: PipelineConfig = DEFAULT_CONFIG) -> int:
    """Write the yield_to cells back onto the layer. Returns rows changed.

    `cells` is keyed by the feature_id the pipeline used, which for QGIS
    features is '<layer id>:<fid>'.
    """
    return write_field(layer, cells, cfg.schema.yield_to)


def write_field(layer, cells: Dict[str, str], field: str) -> int:
    """Write {feature_id: value} into `field` on `layer`. Returns rows changed.

    Keys belonging to another layer ('<other id>:<fid>') are skipped, so the
    same dict can be offered to every layer in turn.
    """
    if not cells: return 0
    ensure_field(layer, field)
    index = layer.fields().indexFromName(field)
    if index < 0:
        raise RuntimeError(f"could not create or find the '{field}' field")

    prefix = f"{layer.id()}:"
    changed = 0
    if not layer.isEditable():
        layer.startEditing()
    for feature_id, value in cells.items():
        key = str(feature_id)
        if key.startswith(prefix):
            fid = int(key[len(prefix):])
        elif key.isdigit():
            fid = int(key)
        else:
            continue                      # a feature from another layer
        fld=layer.fields()[index]
        if fld.length()>0 and isinstance(value,str) and len(value)>fld.length():
            raise RuntimeError(f'{field} exceeds schema length {fld.length()} for feature {fid}')
        if not layer.changeAttributeValue(fid, index, value):
            raise RuntimeError(f'Could not write {field} for feature {fid}')
        changed += 1
    return changed


def commit(layer) -> None:
    if layer.isEditable() and not layer.commitChanges():
        errors = "; ".join(layer.commitErrors())
        layer.rollBack()
        raise RuntimeError(f"could not save edits to {layer.name()}: {errors}")


def write_geometry(layer, shapes: Dict[str, List[Point]], source_crs) -> int:
    """Apply explicitly approved line-geometry changes in source layer CRS."""
    from qgis.core import QgsGeometry, QgsPointXY
    transform = make_transform_geometry(source_crs, layer.crs())
    if shapes and not layer.isEditable():
        layer.startEditing()
    count = 0
    for fid_key, points in shapes.items():
        key = str(fid_key)
        prefix = f"{layer.id()}:"
        if not key.startswith(prefix):
            continue
        fid = int(key[len(prefix):])
        geometry = QgsGeometry.fromPolylineXY([QgsPointXY(*xy) for xy in points])
        if transform is not None:
            if geometry.transform(transform) != 0:
                raise RuntimeError(f"cannot reproject geometry for fid={fid}")
        if layer.changeGeometry(fid, geometry):
            count += 1
    return count


def make_transform_geometry(source_crs, target_crs):
    if source_crs is None or source_crs == target_crs:
        return None
    from qgis.core import QgsCoordinateTransform, QgsProject
    return QgsCoordinateTransform(source_crs, target_crs, QgsProject.instance())


# ------------------------------------------------------------ yield lines ---

YIELD_LINE_FIELDS = [
    ("road_id", "String"), ("way_id", "String"), ("movement", "String"),
    ("turn", "String"), ("yield_count", "Int"), ("yield_to", "String"),
]


def yield_lines_layer(lines: Sequence[dict], crs, name: str = "Yield lines"):
    """Build an in-memory line layer from the pipeline's yield-line records."""
    from qgis.core import (QgsFeature, QgsField, QgsGeometry, QgsPointXY,
                           QgsVectorLayer)
    from qgis.PyQt.QtCore import QVariant

    uri = f"LineString?crs={crs.authid()}" if hasattr(crs, "authid") else "LineString"
    layer = QgsVectorLayer(uri, name, "memory")
    provider = layer.dataProvider()
    qt_type = {"String": QVariant.String, "Int": QVariant.Int}
    provider.addAttributes([QgsField(n, qt_type[t], len=2000 if t == "String" else 10)
                            for n, t in YIELD_LINE_FIELDS])
    layer.updateFields()

    features = []
    for record in lines:
        feature = QgsFeature(layer.fields())
        feature.setGeometry(QgsGeometry.fromPolylineXY(
            [QgsPointXY(x, y) for x, y in record["geometry"]]))
        feature.setAttributes([record.get(n) for n, _ in YIELD_LINE_FIELDS])
        features.append(feature)
    provider.addFeatures(features)
    layer.updateExtents()
    return layer


# ------------------------------------------------------------- wait lines ---

def find_layer(name: str):
    from qgis.core import QgsProject
    matches = QgsProject.instance().mapLayersByName(name)
    return matches[0] if matches else None


def wait_lines_layer(crs, cfg: PipelineConfig = DEFAULT_CONFIG,
                     template_layer=None, name=None, register=True):
    """Create a review layer with the SAME fields as the original HD map.

    This is essential: the old seven-column layer dropped most source fields
    and copying its features back into the HD map was error-prone.
    """
    from qgis.core import QgsField, QgsProject, QgsVectorLayer
    from qgis.PyQt.QtCore import QVariant

    name = name or cfg.wait_lines.layer_name
    layer = find_layer(name) if register else None
    if layer is not None:
        # V2 review layers had only seven columns. Extend them to the full
        # schema in-place, preserving their already-drawn features.
        if template_layer is not None:
            existing = {fld.name() for fld in layer.fields()}
            missing = [QgsField(fld) for fld in template_layer.fields()
                       if fld.name() not in existing]
            if missing:
                if layer.isEditable():
                    for fld in missing:
                        if not layer.addAttribute(fld):
                            raise RuntimeError(f"cannot add {fld.name()} to review layer")
                else:
                    if not layer.dataProvider().addAttributes(missing):
                        raise RuntimeError("could not restore full review schema")
                layer.updateFields()
        return layer
    s = cfg.schema
    uri = f"LineString?crs={crs.authid()}"
    layer = QgsVectorLayer(uri, name, "memory")
    if template_layer is not None:
        fields = [QgsField(f) for f in template_layer.fields()]
        present = {f.name() for f in fields}
        if "fid" not in present:
            fields.append(QgsField("fid", QVariant.LongLong))
        for required in (s.lane_type, s.line_type, s.line_sub,
                         s.re_id, s.traffic_rule, s.yield_to,
                         s.routing_field, s.related_centerline_field):
            if required not in present:
                fields.append(QgsField(required, QVariant.String, len=2000))
    else:
        names = [s.road_id, s.way_id, s.lane_type, s.line_type,
                 s.line_sub, s.re_id, s.traffic_rule, s.yield_to,
                 s.routing_field, s.related_centerline_field]
        fields = [QgsField(n, QVariant.String, len=2000) for n in names]
        fields.append(QgsField('fid', QVariant.LongLong))
    if not layer.dataProvider().addAttributes(fields):
        raise RuntimeError("could not create full HD-map review schema")
    layer.updateFields()
    style_wait_lines(layer)
    if register: QgsProject.instance().addMapLayer(layer)
    return layer


def add_wait_lines(layer, records: Sequence[dict], source_crs, *, generated_cfg=None, diagnostic=False) -> int:
    """Append planned wait lines (geometry in `source_crs`) to `layer`."""
    from qgis.core import QgsFeature, QgsGeometry, QgsPointXY, QgsVectorLayerUtils

    transform = None
    if source_crs is not None and source_crs != layer.crs():
        from qgis.core import QgsCoordinateTransform, QgsProject
        transform = QgsCoordinateTransform(source_crs, layer.crs(),
                                           QgsProject.instance())
    names = [f.name() for f in layer.fields()]
    if generated_cfg is not None:
        required=set(wait_line_attributes(records[0],generated_cfg)) if records else set()
        # routing and related_centerline are tracking columns. If the target
        # layer has not got them the line is still worth writing, so they are
        # dropped rather than failing the whole run.
        optional={generated_cfg.schema.routing_field,
                  generated_cfg.schema.related_centerline_field}
        missing=required-set(names)
        skipped=missing&optional
        missing=missing-optional
        if missing: raise RuntimeError('HD map missing wait-line fields: '+', '.join(sorted(missing)))
        if skipped:
            print('Note: layer has no '+', '.join(sorted(skipped))+' column(s); those values are not written.')
    if not layer.isEditable():
        if not layer.startEditing(): raise RuntimeError('Could not start layer editing')
    added = 0
    for rec in records:
        geom = QgsGeometry.fromPolylineXY(
            [QgsPointXY(x, y) for x, y in rec["geometry"]])
        if transform is not None and geom.transform(transform) != 0:
            raise RuntimeError("Wait line CRS transform failed")
        if generated_cfg is not None or diagnostic:
            # Regulatory elements have no road/way identity. Do not copy ego
            # attributes or invoke provider defaults that could fill those IDs.
            values=wait_line_attributes(rec,generated_cfg) if not diagnostic else {}
            feature=QgsFeature(layer.fields())
            feature.setGeometry(geom)
            feature.setAttributes([values.get(n) for n in names])
        else:
            # Centerline preview preserves the original centerline attributes.
            attrs = {i: rec['attributes'][n] for i,n in enumerate(names)
                     if n in rec['attributes'] and n not in ('__layer_id','__map_fid')}
            feature = QgsVectorLayerUtils.createFeature(layer, geom, attrs)
            if 'fid' in rec['attributes'] and 'fid' in names:
                feature.setAttribute('fid',rec['attributes']['fid'])
        if layer.addFeature(feature):
            if generated_cfg is not None:
                verify_wait_line_feature(feature,rec,generated_cfg)
            added += 1
    return added


def wait_line_attributes(record, cfg):
    """The attributes written for a generated de341.

    The code itself comes from cfg.wait_lines.new_code_written rather than a
    literal, so changing how it is spelled is a config change in one place.
    """
    s = cfg.schema
    code = cfg.wait_lines.new_code_written
    a = record['attributes']
    for key, value in ((s.lane_type, s.regulatory_element_value),
                       (s.line_type, s.traffic_sign_value),
                       (s.line_sub, code)):
        if a.get(key) != value:
            raise RuntimeError(f'Invalid generated wait-line {key}: {a.get(key)!r}')
    if (not a.get(s.re_id) or not a.get(s.yield_to)
            or not isinstance(a.get('fid'), int) or a['fid'] <= 0):
        raise RuntimeError('Generated wait line requires FID, re_id and yield_to')
    return {s.road_id: None, s.way_id: None,
            s.lane_type: s.regulatory_element_value,
            s.line_type: s.traffic_sign_value,
            s.line_sub: code,
            s.re_id: a[s.re_id],
            s.yield_to: a[s.yield_to],
            # Carried through so the review layer actually shows them.
            s.routing_field: a.get(s.routing_field),
            s.related_centerline_field: a.get(s.related_centerline_field),
            'fid': a['fid']}


def verify_wait_line_feature(feature, record, cfg):
    for key,value in wait_line_attributes(record,cfg).items():
        if _cell_text(feature[key])!=_cell_text(value):
            raise RuntimeError(f'Generated wait line {key} read-back mismatch: expected {value!r}, got {feature[key]!r}')


def add_generated_wait_lines(layer, records, source_crs, cfg):
    return add_wait_lines(layer,records,source_crs,generated_cfg=cfg)


def show_validated_preview(records, crs, cfg, template_layer):
    """New full-schema preview; never consumed as a source of regulatory IDs."""
    if not records: return None
    base='Validated de341 preview'; name=base; i=2
    while find_layer(name) is not None:
        name=f'{base} ({i})'; i+=1
    lyr=wait_lines_layer(crs,cfg,template_layer=template_layer,name=name)
    try:
        if add_generated_wait_lines(lyr,records,crs,cfg)!=len(records):
            raise RuntimeError('Could not create all validated preview features')
        commit(lyr)
        expected={(int(r['attributes']['fid']),r['attributes'][cfg.schema.re_id]) for r in records}
        actual={(int(f['fid']),str(f[cfg.schema.re_id])) for f in lyr.getFeatures()}
        if expected!=actual: raise RuntimeError('Preview provider changed requested IDs')
        verify_generated_cells(lyr,records,cfg)
        return lyr
    except Exception:
        from qgis.core import QgsProject
        QgsProject.instance().removeMapLayer(lyr.id())
        raise


def centerline_preview_records(result, cells, traffic_rules, cfg):
    """Full-schema planned centerlines; retain map FID, not QGIS internal ID."""
    records=[]
    for m in result.junction.movements:
        if m.is_vru: continue
        attrs={k:v for k,v in m.raw.items() if not k.startswith('__') and k!='fid'}
        if m.raw.get('__map_fid') is not None:
            attrs['fid']=m.raw['__map_fid']
        attrs[cfg.schema.yield_to]=cells[m.feature_id]
        if m.feature_id in traffic_rules:
            attrs[cfg.schema.traffic_rule]=traffic_rules[m.feature_id]
        records.append({'attributes':attrs,'geometry':m.geometry})
    return records


def show_centerline_preview(result, cells, traffic_rules, crs, cfg, template_layer):
    """Dry-run only: inspect planned yield_to and traffic_rule without edits."""
    from qgis.core import QgsProject, QgsLineSymbol
    records=centerline_preview_records(result,cells,traffic_rules,cfg)
    if not records: return None
    base='Planned centerline attributes - PREVIEW'; name=base; i=2
    while find_layer(name) is not None:
        name=f'{base} ({i})'; i+=1
    lyr=wait_lines_layer(crs,cfg,template_layer=template_layer,name=name)
    try:
        if add_wait_lines(lyr,records,crs)!=len(records):
            raise RuntimeError('Could not create complete centerline preview')
        commit(lyr)
        lyr.renderer().setSymbol(QgsLineSymbol.createSimple({'color':'100,130,220,150','width':'0.45'}))
        lyr.triggerRepaint()
        return lyr
    except Exception:
        QgsProject.instance().removeMapLayer(lyr.id())
        raise


def _cell_text(value):
    # QGIS may represent empty strings as NULL on some providers.
    return '' if value is None or repr(value)=='NULL' else str(value)


def verify_source_cells(layer, cells, field):
    """Read back every planned attribute in the source edit buffer."""
    prefix=f'{layer.id()}:'
    for key,value in cells.items():
        key=str(key)
        if key.startswith(prefix): fid=int(key[len(prefix):])
        elif key.isdigit(): fid=int(key)
        else: raise RuntimeError(f'Cannot write {field}: source feature {key} belongs to another layer')
        f=layer.getFeature(fid)
        if not f.isValid() or _cell_text(f[field])!=_cell_text(value):
            raise RuntimeError(f'{field} read-back mismatch for feature {fid}')


def verify_generated_cells(layer, records, cfg):
    """Verify provider preserved each allocated FID, ID and yield_to value."""
    s=cfg.schema
    expected={(int(r['attributes']['fid']),r['attributes'][s.re_id]):r for r in records}
    actual={(int(f['fid']),str(f[s.re_id])):f for f in layer.getFeatures()}
    if set(expected)!=set(actual): raise RuntimeError('Generated layer changed IDs')
    for key,record in expected.items():
        verify_wait_line_feature(actual[key],record,cfg)


def style_wait_lines(layer) -> None:
    from qgis.core import QgsLineSymbol
    symbol = QgsLineSymbol.createSimple({
        "color": "230,120,0,255", "width": "0.9", "capstyle": "flat",
        "line_style": "dash"})
    layer.renderer().setSymbol(symbol)
    layer.triggerRepaint()


def style_yield_lines(layer) -> None:
    """Red bars, thicker where a movement yields to more traffic."""
    from qgis.core import QgsLineSymbol
    symbol = QgsLineSymbol.createSimple({
        "color": "200,30,30,255", "width": "0.9", "capstyle": "flat"})
    layer.renderer().setSymbol(symbol)
    layer.triggerRepaint()


def show_diagnostic_preview(records, crs, cfg, template_layer):
    """Red dashed candidates, deliberately not regulatory elements."""
    if not records: return None
    from qgis.core import QgsLineSymbol
    base='REVIEW ONLY - unvalidated wait lines'; name=base; i=2
    while find_layer(name) is not None:
        name=f'{base} ({i})'; i+=1
    lyr=wait_lines_layer(crs,cfg,template_layer=template_layer,name=name)
    # Diagnostics live in the console, not in HD-map attribute tables.
    # Geometry is unvalidated: never give it a regulatory classification or ID.
    if add_wait_lines(lyr,records,crs,diagnostic=True)!=len(records):
        raise RuntimeError('Could not create diagnostic preview')
    commit(lyr)
    lyr.renderer().setSymbol(QgsLineSymbol.createSimple({'color':'220,40,40,255','width':'1.1','line_style':'dash'}))
    lyr.triggerRepaint()
    return lyr


# Session-only, survives console script reload; resets when QGIS exits.
def generated_regulatory_context(source, cfg, work_crs):
    from qgis.core import QgsProject
    result=[]
    for layer in QgsProject.instance().mapLayers().values():
        if layer is source or not hasattr(layer,'fields'): continue
        if layer.name().startswith(('Generated de341','Validated de341 preview','Wait lines')):
            result.extend(collect_regulatory_elements(layer,cfg,work_crs))
    return result


def session_allocator(source, cfg, extra_layers=()):
    import sys
    from qgis.core import QgsProject
    from qgis.PyQt.QtWidgets import QInputDialog
    from .wait_lines import ReIdAllocator
    ids=set(); fids=set()
    layers={l.id():l for l in [source,*extra_layers,*QgsProject.instance().mapLayers().values()] if l is not None and hasattr(l,'fields')}
    for layer in layers.values():
        names={f.name() for f in layer.fields()}
        if layer is not source and cfg.schema.re_id not in names: continue
        found,_=collect_id_context(layer,cfg); ids.update(found)
        if 'fid' in names:
            for feat in layer.getFeatures():
                value=str(feat['fid'])
                if value.isdigit(): fids.add(int(value))
    states=getattr(sys,'_yield_v33_id_sessions',None)
    if states is None: states={}; sys._yield_v33_id_sessions=states
    key=source.id()
    if key not in states:
        default=ReIdAllocator(ids,cfg.wait_lines.re_id_prefix,existing_fids=fids)
        text,ok=QInputDialog.getText(None,'Yield automation: starting IDs',
            'Enter starting FID, starting re_id (e.g. 8000, re_1200):',
            text=f'{default.fid_number+1}, {default.prefix}{default.number+1}')
        if not ok: raise RuntimeError('ID allocation cancelled; nothing written.')
        import re
        m=re.fullmatch(r'\s*(\d+)\s*,\s*(?:re_)?(\d+)\s*',text,re.I)
        if not m or min(map(int,m.groups()))<1: raise RuntimeError('Enter two positive integers, e.g. 8000, re_1200.')
        start_fid,start_re=map(int,m.groups())
    else:
        start_fid,start_re=states[key]
    alloc=ReIdAllocator(ids,cfg.wait_lines.re_id_prefix,start_re=start_re,start_fid=start_fid,existing_fids=fids)
    return alloc


def remember_allocator(source, allocator):
    import sys
    if allocator is not None:
        sys._yield_v33_id_sessions[source.id()]=(allocator.fid_number+1,allocator.number+1)


def save_generated_layer(records, crs, cfg, template_layer):
    """Save the fresh output before linking the source. Never link to volatile memory."""
    from qgis.core import QgsProject, QgsVectorFileWriter, QgsVectorLayer
    from qgis.PyQt.QtWidgets import QFileDialog
    from pathlib import Path
    from uuid import uuid4
    # Choose the output folder only on the first successful generation in this
    # QGIS session. Subsequent selected intersections use the same folder.
    import sys
    folders=getattr(sys,'_yield_v36_output_folders',None)
    if folders is None: folders={}; sys._yield_v36_output_folders=folders
    folder=folders.get(template_layer.id())
    if not folder or not Path(folder).is_dir():
        folder=QFileDialog.getExistingDirectory(None,'Choose folder for generated de341 GeoPackage')
        if not folder: raise RuntimeError('Output folder cancelled; no centerline links written.')
        folders[template_layer.id()]=folder
    path=str(Path(folder)/('yield_de341_'+uuid4().hex[:12]+'.gpkg'))
    # Private in-memory staging layer; never added to the QGIS project.
    preview=wait_lines_layer(crs,cfg,template_layer=template_layer,name='de341 staging',register=False)
    try:
        if add_generated_wait_lines(preview,records,crs,cfg)!=len(records):
            raise RuntimeError('Could not stage all generated wait lines')
        commit(preview)
        verify_generated_cells(preview,records,cfg)
        options=QgsVectorFileWriter.SaveVectorOptions()
        options.driverName='GPKG'; options.layerName='generated_de341'
        result=QgsVectorFileWriter.writeAsVectorFormatV3(preview,path,QgsProject.instance().transformContext(),options)
        if result[0]!=QgsVectorFileWriter.NoError: raise RuntimeError(f'GeoPackage save failed: {result}')
        output=QgsVectorLayer(path+'|layername=generated_de341','Generated de341 - '+Path(path).stem[-12:],'ogr')
        if not output.isValid() or output.featureCount()!=len(records): raise RuntimeError('Saved output could not be verified: '+path)
        expected={(int(r['attributes']['fid']),r['attributes'][cfg.schema.re_id]) for r in records}
        actual={(int(f['fid']),str(f[cfg.schema.re_id])) for f in output.getFeatures()}
        if expected!=actual: raise RuntimeError('Provider changed requested IDs: '+path)
        verify_generated_cells(output,records,cfg)
        style_wait_lines(output); QgsProject.instance().addMapLayer(output)
        return output
    finally:
        if preview is not None and preview.isEditable(): preview.rollBack()


def add_review_layer(records, crs, cfg, template_layer, name=None):
    """Create a VISIBLE in-memory layer holding the generated wait lines.

    Testing-phase output. The layer carries every column of the source layer
    so the attribute table looks like the main file; only lane_type,
    line_type, line_sub, re_id, yield_to and routing hold a value.

    In-memory means it disappears when QGIS closes. That is deliberate while
    the geometry is still being judged by eye - nothing is written to disk and
    nothing has to be cleaned up afterwards. Use "Make Permanent" on the layer
    to keep one.
    """
    from qgis.core import QgsProject
    from datetime import datetime

    if name is None:
        name = 'Wait lines ' + datetime.now().strftime('%H:%M:%S')
    layer = wait_lines_layer(crs, cfg, template_layer=template_layer,
                             name=name, register=False)
    added = add_generated_wait_lines(layer, records, crs, cfg)
    if added != len(records):
        raise RuntimeError(f'only {added} of {len(records)} wait lines could be added')
    commit(layer)
    verify_generated_cells(layer, records, cfg)
    style_wait_lines(layer)
    QgsProject.instance().addMapLayer(layer)
    return layer
