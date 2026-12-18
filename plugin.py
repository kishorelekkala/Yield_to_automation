"""Register the Processing provider, and put a button on the toolbar.

The provider alone adds nothing visible: a Processing algorithm lives in the
Processing Toolbox panel, which is often closed, so the plugin looks like it
did not install. The toolbar action is there to be findable - it opens the same
algorithm dialog the Toolbox entry does.
"""

import os

from qgis.core import QgsApplication
from qgis.PyQt.QtGui import QIcon
from qgis.PyQt.QtWidgets import QAction

from .provider import YieldAutomationProvider

ALGORITHM = "yieldautomation:populate_yield_to_whole_layer"
MENU = "&Yield Automation"


def plugin_icon():
    return QIcon(os.path.join(os.path.dirname(__file__), "icon.png"))


class YieldAutomationPlugin:
    def __init__(self, iface):
        self.iface = iface
        self.provider = None
        self.action = None

    def initGui(self):              # noqa: N802
        self.provider = YieldAutomationProvider()
        QgsApplication.processingRegistry().addProvider(self.provider)

        self.action = QAction(plugin_icon(),
                              "Populate yield_to (whole layer)",
                              self.iface.mainWindow())
        self.action.setToolTip(
            "Yield Automation - find every intersection in the layer, "
            "generate de341 wait lines, and apply yield_to and traffic_rule "
            "updates to the source layer in an unsaved edit buffer.")
        self.action.triggered.connect(self.run)
        self.iface.addToolBarIcon(self.action)
        self.iface.addPluginToMenu(MENU, self.action)

    def unload(self):
        if self.action is not None:
            self.iface.removeToolBarIcon(self.action)
            self.iface.removePluginMenu(MENU, self.action)
            self.action = None
        if self.provider is not None:
            QgsApplication.processingRegistry().removeProvider(self.provider)
            self.provider = None

    def run(self):
        # Imported here, not at module level: processing is itself a plugin and
        # may not be loaded yet while this one is being constructed.
        from processing import execAlgorithmDialog
        execAlgorithmDialog(ALGORITHM, {})
