"""Yield Automation - whole-layer yield_to for HD lane maps."""


def classFactory(iface):            # noqa: N802 - QGIS fixes this name
    from .plugin import YieldAutomationPlugin
    return YieldAutomationPlugin(iface)
