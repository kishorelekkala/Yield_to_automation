import os

from qgis.core import QgsProcessingProvider
from qgis.PyQt.QtGui import QIcon

from .yield_to_algorithm import WholeLayerYieldAlgorithm


class YieldAutomationProvider(QgsProcessingProvider):
    def loadAlgorithms(self):       # noqa: N802
        self.addAlgorithm(WholeLayerYieldAlgorithm())

    def id(self):
        return "yieldautomation"

    def name(self):
        return "Yield Automation"

    def longName(self):             # noqa: N802
        return "Yield Automation - HD lane map yield_to"

    def icon(self):
        return QIcon(os.path.join(os.path.dirname(__file__), "icon.png"))
