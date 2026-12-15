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


@pytest.mark.parametrize(
    ("layout_name", "stem"),
    [("/abs/x", "_abs_x"), ("../x", "_x"), ("Map / North", "Map _ North"), ("..", "atlas")],
)
def test_atlas_images_stay_inside_the_output_folder(
    plugin_handlers, tmp_path, monkeypatch, layout_name, stem
):
    """os.path.join(output_path, "/abs/x") is "/abs/x": the layout name escaped the folder."""
    layout_mod = plugin_handlers.layout
    handlers = layout_mod.LayoutHandlers()
    layout = MagicMock()
    layout.atlas.return_value.enabled.return_value = True
    handlers._get_layout = lambda _name: layout
    export = MagicMock(return_value=(layout_mod.LAYOUT_SUCCESS, ""))
    monkeypatch.setattr(layout_mod.QgsLayoutExporter, "exportToImage", export)

    handlers.export_atlas(layout_name, str(tmp_path), format="png")

    base = export.call_args.args[1]
    assert base == str(tmp_path / stem)


@pytest.mark.parametrize("name", ["../../evil", "a/b", "a\\b", "..", "."])
def test_a_model_name_cannot_leave_the_models_folder(plugin_handlers, name):
    class Server(plugin_handlers.processing.ProcessingHandlers, plugin_handlers.base.HandlerBase):
        LOG_TAG = "test"

    with pytest.raises(plugin_handlers.processing.CommandError, match="cannot contain"):
        Server().create_processing_model(name=name, steps=[{"algorithm": "native:buffer"}])
