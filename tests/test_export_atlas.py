"""Atlas commands: say why an export failed, and leave nothing half-configured.

QGIS fails the export with an empty error string when the coverage layer is
empty or the filter matches nothing, so the caller read "Atlas export failed: ".
"""

from unittest.mock import MagicMock

import pytest


def test_an_empty_atlas_is_refused_with_the_reason(plugin_handlers, tmp_path):
    layout_mod = plugin_handlers.layout
    handlers = layout_mod.LayoutHandlers()
    layout = MagicMock()
    layout.atlas.return_value.enabled.return_value = True
    layout.atlas.return_value.updateFeatures.return_value = 0
    handlers._get_layout = lambda _name: layout
    out = tmp_path / "atlas"
    with pytest.raises(layout_mod.CommandError, match="no features"):
        handlers.export_atlas("L", str(out), format="png")
    assert not out.exists()


def test_a_bad_atlas_filter_changes_nothing(plugin_handlers):
    class Server(plugin_handlers.layout.LayoutHandlers, plugin_handlers.base.HandlerBase):
        pass

    def bad_filter(layer, expression):
        raise plugin_handlers.base.CommandError("Expression parse error: syntax")

    server = Server()
    layout = MagicMock()
    server._get_layout = lambda _name: layout
    server._get_vector_layer = lambda _id: MagicMock()
    server._check_filter_expression = bad_filter

    with pytest.raises(plugin_handlers.base.CommandError, match="parse error"):
        server.configure_atlas("L", "pts", filter_expression='"v" >')

    layout.atlas.return_value.setEnabled.assert_not_called()
    layout.atlas.return_value.setCoverageLayer.assert_not_called()
