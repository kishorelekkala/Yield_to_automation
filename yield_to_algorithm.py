"""Processing Toolbox entry point: Populate yield_to (whole layer).

A shell over `yield_pipeline.whole_layer.run_whole_layer`.
"""

import re
from qgis.core import (QgsCoordinateReferenceSystem, QgsCoordinateTransform,
                       QgsFeature, QgsFeatureSink, QgsField, QgsFields,
                       QgsGeometry, QgsPointXY, QgsProcessing,
                       QgsProcessingAlgorithm, QgsProcessingException,
                       QgsProcessingParameterBoolean,
                       QgsProcessingParameterFeatureSink,
                       QgsProcessingParameterNumber,
                       QgsProcessingParameterString,
                       QgsProcessingParameterVectorLayer, QgsProject,
                       QgsWkbTypes)
from qgis.PyQt.QtCore import QCoreApplication, QVariant
from qgis.PyQt.QtGui import QIcon

# Relative, so the plugin always loads the engine shipped inside it.
#
# Importing it as a bare `yield_pipeline` meant any other folder on QGIS's path
# with that name won instead. An older checkout left on sys.path -
# .../Desktop/Annotation rules/Yield automation/Yield_Automation - shadowed it
# and the plugin died at load with "No module named yield_pipeline.whole_layer":
# the package was found, just the wrong copy of it. A reload loop over those
# modules made it worse, since it reloaded whichever copy had been found.
from .yield_pipeline import qgis_adapter as qa
from .yield_pipeline.config import DEFAULT_CONFIG
from .yield_pipeline.wait_lines import ReIdAllocator
from .yield_pipeline.whole_layer import run_whole_layer

LAYER = "INPUT"
START_FID = "START_FID"
START_RE_ID = "START_RE_ID"
WAIT = "GENERATE_WAIT_LINES"
WAIT_LINES = "WAIT_LINES"
GAPS = "GAPS"

GAP_FIELDS = [("junction_id", 20), ("fid", 120), ("road_id", 30),
              ("way_id", 30), ("lane_type", 30), ("missing", 120),
              ("consequence", 300), ("blocking", 8)]


def _fields(spec):
    fields = QgsFields()
    for name, length in spec:
        field = QgsField(name, QVariant.String)
        field.setLength(length)
        fields.append(field)
    return fields


def _utm_for(extent, source_crs):
    """The UTM zone the data sits in. The engine always works in metres."""
    centre = extent.center()
    if not source_crs.isGeographic():
        return source_crs
    zone = int((centre.x() + 180.0) / 6.0) + 1
    code = (32600 if centre.y() >= 0 else 32700) + zone
    return QgsCoordinateReferenceSystem.fromEpsgId(code)


def _parse_start_re(value):
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    m = re.fullmatch(r"(?:re_)?(\d+)", text, re.I)
    if not m or int(m.group(1)) < 1:
        raise QgsProcessingException(
            f"Invalid starting re_id '{text}'. Enter e.g. 're_1200' or '1200'.")
    return int(m.group(1))


class WholeLayerYieldAlgorithm(QgsProcessingAlgorithm):

    def tr(self, text):
        return QCoreApplication.translate("WholeLayerYieldAlgorithm", text)

    def createInstance(self):       # noqa: N802
        return WholeLayerYieldAlgorithm()

    def icon(self):
        import os
        return QIcon(os.path.join(os.path.dirname(__file__), "icon.png"))

    def name(self):
        return "populate_yield_to_whole_layer"

    def displayName(self):          # noqa: N802
        return self.tr("Populate yield_to (whole layer)")

    def group(self):
        return self.tr("HD lane map")

    def groupId(self):              # noqa: N802
        return "hdlanemap"

    def shortHelpString(self):      # noqa: N802
        return self.tr(
            "Finds every intersection in the layer from lane_morphology, "
            "resolves each one on its own, generates de341 wait lines using "
            "your starting FID and re_id, and writes the updated yield_to and "
            "traffic_rule values onto the selected layer in an UNSAVED edit "
            "buffer so you can review them before saving.\n\n"
            "Click the Save Layer Edits button (or toggle editing off and "
            "confirm Save) on the main layer to persist changes, or Roll Back "
            "to discard them.")

    def initAlgorithm(self, config=None):       # noqa: N802
        self.addParameter(QgsProcessingParameterVectorLayer(
            LAYER, self.tr("HD lane map layer"), [QgsProcessing.TypeVectorLine]))
        self.addParameter(QgsProcessingParameterNumber(
            START_FID,
            self.tr("Starting FID for generated wait lines (0 = auto next available)"),
            type=QgsProcessingParameterNumber.Integer,
            defaultValue=0,
            minValue=0,
            optional=True))
        self.addParameter(QgsProcessingParameterString(
            START_RE_ID,
            self.tr("Starting re_id for generated wait lines (e.g. re_1200; blank = auto)"),
            defaultValue="",
            optional=True))
        self.addParameter(QgsProcessingParameterBoolean(
            WAIT, self.tr("Generate de341 wait lines"), defaultValue=True))
        # No "proposed yield_to" layer: the values go straight into the
        # source layer's edit buffer, so a third layer repeating them is noise.
        self.addParameter(QgsProcessingParameterFeatureSink(
            WAIT_LINES, self.tr("Wait lines")))
        self.addParameter(QgsProcessingParameterFeatureSink(
            GAPS, self.tr("Missing information")))

    def processAlgorithm(self, parameters, context, feedback):   # noqa: N802
        layer = self.parameterAsVectorLayer(parameters, LAYER, context)
        if layer is None:
            raise QgsProcessingException(self.tr("No input layer"))

        raw_start_fid = self.parameterAsInt(parameters, START_FID, context)
        start_fid = raw_start_fid if raw_start_fid and raw_start_fid > 0 else None
        raw_start_re = self.parameterAsString(parameters, START_RE_ID, context)
        start_re = _parse_start_re(raw_start_re)
        want_wait_lines = self.parameterAsBool(parameters, WAIT, context)

        deleted_lines = added_lines = 0
        source_crs = layer.crs()
        working_crs = _utm_for(layer.extent(), source_crs)
        to_metres = QgsCoordinateTransform(source_crs, working_crs,
                                           QgsProject.instance())
        back = QgsCoordinateTransform(working_crs, source_crs,
                                      QgsProject.instance())
        feedback.pushInfo(
            f"{layer.name()}: {layer.featureCount()} feature(s), "
            f"{source_crs.authid()} -> working in {working_crs.authid()}")

        names = [f.name() for f in layer.fields()]
        features = []
        for feature in layer.getFeatures():
            geometry = feature.geometry()
            if geometry is None or geometry.isEmpty():
                continue
            points = geometry.asPolyline() or (
                max(geometry.asMultiPolyline(), key=len)
                if geometry.isMultipart() and geometry.asMultiPolyline() else [])
            if len(points) < 2:
                continue
            attributes = {}
            for name in names:
                val = feature[name]
                attributes[name] = None if (val is None or repr(val) == "NULL") else val
            attributes["__map_fid"] = attributes.get("fid")
            attributes["fid"] = f"{layer.id()}:{feature.id()}"
            features.append({
                "attributes": attributes,
                "geometry": [(p.x(), p.y())
                             for p in (to_metres.transform(q) for q in points)],
            })

        cfg = DEFAULT_CONFIG
        result = run_whole_layer(
            features, cfg, feedback,
            start_re=start_re,
            start_fid=start_fid,
        )

        # Override yield_to and traffic_rule on the main layer in an UNSAVED edit buffer
        s = cfg.schema
        updated_yield_to = 0
        updated_traffic_rule = 0
        if result.centerline_yield_to or result.traffic_rule or result.wait_line_updates or result.wait_line_re_id_fixes:
            if not layer.isEditable():
                if not layer.startEditing():
                    raise QgsProcessingException(
                        f"Could not start edit session on '{layer.name()}'.")
            try:
                if result.centerline_yield_to:
                    updated_yield_to = self._apply_field_edits(
                        layer, result.centerline_yield_to, s.yield_to, length=2000)
                if result.traffic_rule:
                    updated_traffic_rule = self._apply_field_edits(
                        layer, result.traffic_rule, s.traffic_rule, length=2000)
                if result.wait_line_updates:
                    self._apply_field_edits(
                        layer, result.wait_line_updates, s.yield_to, length=2000)
                if result.wait_line_re_id_fixes:
                    self._apply_field_edits(
                        layer, result.wait_line_re_id_fixes, s.re_id, length=255)
                # A re-run replaces the wait lines it made before. Delete the
                # superseded features first, then add the new ones, so the
                # layer holds one de341 per lane however often this is run.
                deleted_lines = self._delete_features(
                    layer, result.wait_lines_to_delete)
                if want_wait_lines:
                    added_lines = self._add_wait_lines_to_source(
                        layer, result.wait_lines, back, cfg)
            except Exception as exc:
                raise QgsProcessingException(str(exc)) from exc
            # Intentionally DO NOT call layer.commitChanges() / qa.commit(layer)!
            # Keep the layer in edit mode (pencil icon active) so the user can
            # inspect the changes and manually click Save or Roll Back.
            layer.triggerRepaint()

        for line in self._summary(result, updated_yield_to, updated_traffic_rule,
                                  layer.name()):
            feedback.pushInfo(line)
        if deleted_lines or added_lines:
            feedback.pushInfo(
                f"  wait lines    : {added_lines} added to '{layer.name()}', "
                f"{deleted_lines} superseded one(s) removed")

        wait_sink, wait_id = self.parameterAsSink(
            parameters, WAIT_LINES, context, self._wait_fields(layer, cfg),
            QgsWkbTypes.LineString, source_crs)
        gap_sink, gap_id = self.parameterAsSink(
            parameters, GAPS, context, _fields(GAP_FIELDS),
            QgsWkbTypes.LineString, source_crs)

        if want_wait_lines:
            wait_field_names = [f.name() for f in self._wait_fields(layer, cfg)]
            for row in result.wait_lines:
                attrs = row.get("attributes", {})
                self._add(wait_sink, back, row.get("geometry", []),
                          [self._wait_cell(attrs.get(name), name)
                           for name in wait_field_names])

        for gap in result.gaps:
            self._add(gap_sink, back, gap.geometry,
                      [self._cell(getattr(gap, name)) for name, _ in GAP_FIELDS])

        return {WAIT_LINES: wait_id, GAPS: gap_id}

    # ------------------------------------------------------------------
    @staticmethod
    def _delete_features(layer, cells):
        """Remove features by feature_id. Only ones this run supersedes."""
        prefix = f"{layer.id()}:"
        gone = 0
        for feature_id in cells:
            key = str(feature_id)
            if key.startswith(prefix):
                key = key[len(prefix):]
            if not key.isdigit():
                continue
            if layer.deleteFeature(int(key)):
                gone += 1
        return gone

    def _add_wait_lines_to_source(self, layer, rows, back, cfg):
        """Put the generated de341 features into the source layer too.

        Without this the lane's traffic_rule points at a wait line that lives
        only in a temporary layer. Save the edits, close QGIS, run again, and
        every one of those links reads as a missing regulatory element: on
        TEST_200 that was 1907 of them, blocking 341 of 558 junctions. The
        wait line has to live where the link that names it lives.
        """
        names = [f.name() for f in layer.fields()]
        added = 0
        for row in rows:
            points = row.get("geometry") or []
            if len(points) < 2:
                continue
            attrs = row.get("attributes", {})
            feature = QgsFeature(layer.fields())
            for name in names:
                if name in attrs:
                    feature.setAttribute(name, self._wait_cell(attrs[name], name))
            feature.setGeometry(QgsGeometry.fromPolylineXY(
                [back.transform(QgsPointXY(x, y)) for x, y in points]))
            if layer.addFeature(feature):
                added += 1
        return added

    @staticmethod
    def _apply_field_edits(layer, cells, field_name, length=2000):
        qa.ensure_field(layer, field_name, length=length)
        idx = layer.fields().indexFromName(field_name)
        if idx < 0:
            raise RuntimeError(f"Could not find or create field '{field_name}'.")
        prefix = f"{layer.id()}:"
        changed = 0
        for feature_id, value in cells.items():
            key = str(feature_id)
            if key.startswith(prefix):
                fid = int(key[len(prefix):])
            elif key.isdigit():
                fid = int(key)
            else:
                continue
            feat = layer.getFeature(fid)
            if not feat.isValid():
                continue
            old_val = feat[field_name]
            if qa._cell_text(old_val) == qa._cell_text(value):
                continue
            # Pass skipDefaultValues=True so QGIS default expressions do not overwrite other fields
            if not layer.changeAttributeValue(fid, idx, value, old_val, True):
                raise RuntimeError(f"Could not update '{field_name}' on feature {fid}.")
            changed += 1
        return changed

    def _wait_fields(self, template_layer, cfg):
        """Match the source layer schema so generated wait lines copy cleanly into it."""
        s = cfg.schema
        fields = QgsFields()
        present = set()
        if template_layer is not None:
            for f in template_layer.fields():
                fld = QgsField(f)
                if fld.name() == s.yield_to and fld.length() > 0 and fld.length() < 500:
                    fld.setLength(500)
                fields.append(fld)
                present.add(fld.name())
        if "fid" not in present:
            fields.append(QgsField("fid", QVariant.LongLong))
            present.add("fid")
        for required in (s.road_id, s.way_id, s.lane_type, s.line_type, s.line_sub,
                         s.re_id, s.traffic_rule, s.yield_to,
                         s.routing_field, s.related_centerline_field):
            if required not in present:
                fld = QgsField(required, QVariant.String)
                fld.setLength(500 if required == s.yield_to else 120)
                fields.append(fld)
                present.add(required)
        return fields

    @staticmethod
    def _wait_cell(value, field_name):
        if value is None or isinstance(value, QVariant):
            return None
        if field_name == "fid":
            try:
                return int(value)
            except (TypeError, ValueError):
                return None
        return str(value)

    @staticmethod
    def _cell(value):
        if value is None or isinstance(value, QVariant):
            return ""
        return str(value)

    @staticmethod
    def _add(sink, transform, points, attributes):
        if sink is None or len(points) < 2:
            return
        feature = QgsFeature()
        feature.setGeometry(QgsGeometry.fromPolylineXY(
            [transform.transform(QgsPointXY(x, y)) for x, y in points]))
        feature.setAttributes(attributes)
        sink.addFeature(feature, QgsFeatureSink.FastInsert)

    @staticmethod
    def _summary(result, updated_yield_to, updated_traffic_rule, layer_name):
        counts = result.counts
        lines = [
            f"junctions found : {counts.get('junctions', 0)}",
            f"  processed     : {counts.get('processed', 0)}",
            f"  blocked       : {counts.get('blocked', 0)}",
            f"  failed        : {counts.get('failed', 0)}",
        ]
        if counts.get("cancelled"):
            lines.append(f"  cancelled     : {counts['cancelled']}")
        if counts.get("skipped:split_oversize"):
            lines.append(f"  groups split  : {counts['skipped:split_oversize']}"
                         " (endpoints chained two junctions together)")
        for key in sorted(k for k in counts if k.startswith("skipped:")
                          and k != "skipped:split_oversize"):
            lines.append(f"  not processed : {counts[key]} x {key[8:]}")
        blocking = [g for g in result.gaps if g.blocking]
        if blocking:
            lines.append("blocking gaps")
            seen = {}
            for gap in blocking:
                seen[gap.missing.split()[0]] = seen.get(
                    gap.missing.split()[0], 0) + 1
            for kind, n in sorted(seen.items(), key=lambda kv: -kv[1]):
                lines.append(f"  {n:4} x {kind}")
        lines.append(
            f"Source layer '{layer_name}' updated in UNSAVED edit buffer: "
            f"{updated_yield_to} yield_to cell(s), "
            f"{updated_traffic_rule} traffic_rule cell(s). "
            "Review changes and click Save Layer Edits manually to keep them."
        )
        return lines
