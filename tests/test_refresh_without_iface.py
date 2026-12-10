"""A command that has changed the project must not then fail on a missing view.

Without a QGIS window (PyQGIS offscreen) iface is None: set_layer_property set
the value, then raised on self.iface.mapCanvas(), so the caller read an error
for a change that had been made.
"""

from unittest.mock import MagicMock


def server(plugin_handlers, iface):
    class Server(plugin_handlers.layers.LayerHandlers, plugin_handlers.base.HandlerBase):
        pass

    s = Server()
    s.iface = iface
    layer = MagicMock()
    s._layer = lambda _id: layer
    return s, layer


def test_set_layer_property_without_iface_reports_the_change(plugin_handlers):
    s, layer = server(plugin_handlers, iface=None)
    result = s.set_layer_property("l1", "opacity", 0.5)
    assert result == {"ok": True, "property": "opacity", "value": 0.5}
    layer.setOpacity.assert_called_once_with(0.5)


def test_set_layer_property_with_iface_refreshes_the_canvas(plugin_handlers):
    iface = MagicMock()
    s, _ = server(plugin_handlers, iface=iface)
    s.set_layer_property("l1", "opacity", 0.5)
    iface.mapCanvas.return_value.refresh.assert_called_once_with()


def test_refresh_helpers_skip_a_missing_iface(plugin_handlers):
    base = plugin_handlers.base.HandlerBase()
    base.iface = None
    base._refresh_canvas()
    base._refresh_symbology("l1")
    base.iface = MagicMock()
    base._refresh_symbology("l1")
    base.iface.layerTreeView.return_value.refreshLayerSymbology.assert_called_once_with("l1")
