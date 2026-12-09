"""
RUN THIS IN THE QGIS PYTHON CONSOLE.

    Plugins -> Python Console   (Ctrl+Alt+P)
    click "Show Editor", open this file, press Run.

HOW TO USE IT
    1. Select the centerlines of ONE intersection on the canvas.
    2. Press Run.

What happens:
    * a new layer "Wait lines HH:MM:SS" appears on the map with the generated
      de341 lines, so they can be looked at;
    * on the selected centerlines, yield_to is filled in and the new wait
      line's re_id is appended to traffic_rule.

Nothing outside the selection is touched.

STEP 1 - the folder that CONTAINS the 'yield_pipeline' folder. Leave empty if
this file is still inside that folder.
"""

PIPELINE_PATH = r""

# Paths closer than this (metres) count as conflicting.
CLEARANCE = 0.1

# None = pick a metric CRS automatically. "EPSG:25832" to pin it.
WORK_CRS = None

# None = the layer highlighted in the Layers panel.
LAYER_NAME = None


# ===========================================================================

import os
import sys
import traceback

from qgis.core import QgsProject, QgsCoordinateReferenceSystem, QgsUnitTypes
from qgis.utils import iface


def main():
    root = PIPELINE_PATH or (
        os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        if '__file__' in globals() else '')
    if not os.path.isdir(os.path.join(root, 'yield_pipeline')):
        raise RuntimeError(
            "Set PIPELINE_PATH at the top of this file to the folder that "
            "contains the 'yield_pipeline' folder.")
    if root in sys.path:
        sys.path.remove(root)
    sys.path.insert(0, root)
    for name in list(sys.modules):
        if name == 'yield_pipeline' or name.startswith('yield_pipeline.'):
            del sys.modules[name]

    from yield_pipeline.config import PipelineConfig, GeometryConfig
    from yield_pipeline import qgis_adapter as qa
    from yield_pipeline.selected_workflow import run_selected

    layer = (iface.activeLayer() if not LAYER_NAME
             else next(iter(QgsProject.instance().mapLayersByName(LAYER_NAME)), None))
    if layer is None:
        raise RuntimeError('Click the HD-map layer in the Layers panel first.')

    count = layer.selectedFeatureCount()
    print('=' * 70)
    print('Yield automation')
    print('=' * 70)
    print(f'Layer    : {layer.name()}')
    print(f'Selected : {count} feature(s)')
    if count == 0:
        raise RuntimeError(
            'Nothing is selected. Select the centerlines of one intersection '
            'on the canvas, then press Run again.')

    cfg = PipelineConfig(geometry=GeometryConfig(conflict_clearance=CLEARANCE))
    crs = (QgsCoordinateReferenceSystem(WORK_CRS) if WORK_CRS
           else qa.metric_crs_for(layer)[0])
    if (not crs.isValid() or crs.isGeographic()
            or crs.mapUnits() != QgsUnitTypes.DistanceMeters):
        raise RuntimeError(
            'A projected CRS in metres is required. Set WORK_CRS, '
            'for example "EPSG:25832".')
    print(f'CRS      : {layer.crs().authid()} -> working in {crs.authid()}')
    print()

    try:
        run_selected(layer, cfg, crs)
    finally:
        iface.setActiveLayer(layer)
    print()
    print('Done.')


try:
    main()
except Exception:
    print('Yield automation stopped:\n' + traceback.format_exc())
