"""Handlers that reported ok when QGIS had refused or ignored the request.

Each of these QGIS calls signals failure only through its return value (or a
None), and the handler used to drop it and answer ``ok: True``.
"""

import json
import sys
from unittest.mock import MagicMock

import pytest

from qgis_mcp.helpers import make_render_response


@pytest.fixture
def project(plugin_handlers, monkeypatch):
    """One mocked project instance shared by every handler module."""
    project = MagicMock()
    qgs_project = MagicMock(**{"instance.return_value": project})
    for module in ("base", "layers", "layout", "project", "features"):
        monkeypatch.setattr(getattr(plugin_handlers, module), "QgsProject", qgs_project)
    return project


@pytest.fixture
def vector(plugin_handlers, project):
    layer = MagicMock()
    layer.type.return_value = plugin_handlers.base.LAYER_VECTOR
    layer.readOnly.return_value = False
    project.mapLayer.return_value = layer
    return layer


@pytest.fixture
def server(plugin_handlers):
    h = plugin_handlers

    class Server(
        h.layers.LayerHandlers,
        h.layout.LayoutHandlers,
        h.project.ProjectHandlers,
        h.features.FeatureHandlers,
        h.style.StyleHandlers,
        h.system.SystemHandlers,
        h.base.HandlerBase,
    ):
        LOG_TAG = "test"
        iface = MagicMock()

    return Server()


@pytest.fixture
def CommandError(plugin_handlers):
    return plugin_handlers.base.CommandError


def test_create_layout_refuses_a_duplicate_name(server, project, CommandError):
    project.layoutManager.return_value.addLayout.return_value = False

    with pytest.raises(CommandError, match="Could not add layout 'A'"):
        server.create_layout("A")


def test_cartography_layout_is_removed_again_when_a_part_fails(server, project, monkeypatch):
    def failing(*args, **kwargs):
        raise RuntimeError("no scale bar today")

    # A mocked picture counts as missing, which would fail before the scale bar.
    monkeypatch.setattr(server, "add_layout_picture", MagicMock())
    monkeypatch.setattr(server, "add_layout_scalebar", failing)
    manager = project.layoutManager.return_value

    with pytest.raises(RuntimeError, match="no scale bar"):
        server.create_cartography_layout("A")

    manager.removeLayout.assert_called_once_with(manager.layoutByName.return_value)


def test_cartography_layout_does_not_remove_an_existing_layout(server, project, CommandError):
    manager = project.layoutManager.return_value
    manager.addLayout.return_value = False

    with pytest.raises(CommandError, match="Could not add layout 'A'"):
        server.create_cartography_layout("A")

    manager.removeLayout.assert_not_called()


@pytest.mark.parametrize(
    ("params", "message"),
    [
        ({"page_width": 60, "page_height": 60}, "Use a larger page"),
        ({"legend_width": 250}, "Use a larger page"),
        ({"margin": -5}, "margin must be a number of mm"),
        ({"legend_width": -5}, "legend_width must be a number of mm"),
        ({"page_width": "abc"}, "page_width must be a number of mm"),
        ({"page_width": None}, "page_width must be a number of mm"),
        ({"page_width": float("nan")}, "page_width must be a number of mm"),
        ({"page_height": float("inf")}, "page_height must be a number of mm"),
        ({"margin": True}, "margin must be a number of mm"),
    ],
)
def test_cartography_layout_refuses_a_page_without_room_first(
    server, project, CommandError, params, message
):
    manager = project.layoutManager.return_value

    with pytest.raises(CommandError, match=message):
        server.create_cartography_layout("A", **params)

    manager.addLayout.assert_not_called()


class FakeMap:
    def __init__(self, item_id):
        self._id = item_id

    def id(self):
        return self._id

    def uuid(self):
        return f"uuid-{self._id}"


@pytest.fixture
def layout_with_maps(plugin_handlers, monkeypatch):
    monkeypatch.setattr(plugin_handlers.layout, "QgsLayoutItemMap", FakeMap)
    layout = MagicMock()
    layout.items.return_value = [FakeMap("main"), FakeMap("inset")]
    return layout


def test_layout_map_lookup_refuses_an_unknown_id(server, layout_with_maps, CommandError):
    """Falling back to the first map linked the legend to a map nobody named."""
    with pytest.raises(CommandError, match="Map item not found"):
        server._find_layout_map(layout_with_maps, "typo")


def test_layout_map_lookup_finds_by_id_and_defaults_to_the_first(server, layout_with_maps):
    assert server._find_layout_map(layout_with_maps, "inset").id() == "inset"
    assert server._find_layout_map(layout_with_maps).id() == "main"


def test_atlas_filter_syntax_error_is_reported(server, project, vector, CommandError, monkeypatch):
    monkeypatch.setattr(server, "_check_filter_expression", lambda layer, expression: None)
    layout = project.layoutManager.return_value.layoutByName.return_value
    layout.atlas.return_value.setFilterExpression.return_value = (False, "unexpected EQ")

    with pytest.raises(CommandError, match="unexpected EQ"):
        server.configure_atlas("L", "lid", filter_expression='"a" = = 1')


def test_table_join_refuses_a_missing_field(server, vector, CommandError):
    """addJoin accepts unknown fields, and every joined column then reads NULL."""
    vector.fields.return_value.indexOf.return_value = -1

    with pytest.raises(CommandError, match="Field not found"):
        server.add_table_join("t", "j", "code", "kode")

    vector.addJoin.assert_not_called()


def test_reload_plugin_reports_a_plugin_that_failed_to_start(
    server, plugin_handlers, monkeypatch, CommandError
):
    monkeypatch.setattr(plugin_handlers.system, "active_plugins", ["broken"])
    monkeypatch.setattr(plugin_handlers.system, "reloadPlugin", lambda name: False)

    with pytest.raises(CommandError, match="failed to start"):
        server.reload_plugin("broken")


def test_remove_bookmark_refuses_an_unknown_id(server, project, CommandError):
    project.bookmarkManager.return_value.removeBookmark.return_value = False

    with pytest.raises(CommandError, match="Bookmark not found"):
        server.remove_bookmark("nope")


def test_unknown_color_ramp_is_refused(server, plugin_handlers, monkeypatch, CommandError):
    """It fell back to Spectral/Viridis while the response echoed the requested name."""
    style = MagicMock()
    style.colorRamp.return_value = None
    style.colorRampNames.return_value = ["Spectral", "Viridis"]
    monkeypatch.setattr(
        plugin_handlers.style, "QgsStyle", MagicMock(**{"defaultStyle.return_value": style})
    )

    with pytest.raises(CommandError, match="Unknown color ramp: 'Spectrall'"):
        server._color_ramp("Spectrall")


def test_unknown_field_type_is_refused(server, vector, CommandError):
    """An unknown type became a string field (field_calculator: test_feature_handlers)."""
    vector.fields.return_value.indexOf.return_value = -1
    with pytest.raises(CommandError, match="Unknown field_type"):
        server.add_field("lid", "f", "integer64")

    vector.dataProvider.return_value.addAttributes.assert_not_called()


def test_validate_expression_refuses_an_unknown_layer(server, project, plugin_handlers):
    """Skipping it dropped the column check and answered valid: True."""
    project.mapLayer.return_value = None

    with pytest.raises(plugin_handlers.base.LayerNotFound):
        server.validate_expression("1 = 1", layer_id="nope")


def test_validate_expression_is_invalid_when_the_column_check_fails(
    server, vector, plugin_handlers, monkeypatch
):
    expr = MagicMock()
    expr.hasParserError.return_value = False
    expr.hasEvalError.return_value = True
    expr.evalErrorString.return_value = "Field 'nmae' not found"
    monkeypatch.setattr(plugin_handlers.features, "QgsExpression", lambda text: expr)

    result = server.validate_expression('"nmae" = 1', layer_id="lid")

    assert result["valid"] is False
    assert result["eval_error"] == "Field 'nmae' not found"


def test_render_warnings_reach_the_caller():
    """A layer that failed to draw leaves a blank area in a clean-looking image."""
    content = make_render_response(
        {"base64_data": "AAAA", "warnings": ["wms_1: Connection refused"]}, 800, 600, None
    )

    assert json.loads(content[1].text)["warnings"] == ["wms_1: Connection refused"]


def test_render_without_path_or_warnings_is_just_the_image():
    assert len(make_render_response({"base64_data": "AAAA"}, 800, 600, None)) == 1


# --- failures carry the reason QGIS gave ---------------------------------------


def _layer_with_errors(layer_error, provider_error):
    layer = MagicMock()
    errors = (
        (layer.error.return_value, layer_error),
        (
            layer.dataProvider.return_value.error.return_value,
            provider_error,
        ),
    )
    for error, text in errors:
        error.isEmpty.return_value = not text
        # summary() of an empty QgsError crashes QGIS 3.
        error.summary.side_effect = (
            [text] if text else AssertionError("summary() of an empty error")
        )
    return layer


@pytest.mark.parametrize(
    ("layer_error", "provider_error", "expected"),
    [
        (
            "Cannot open GDAL dataset x",
            "Cannot open GDAL dataset x",
            ": Cannot open GDAL dataset x",
        ),
        ("", "Referenced table t in query not found!", ": Referenced table t in query not found!"),
        ("", "", ""),
    ],
)
def test_load_error_reports_what_qgis_recorded(server, layer_error, provider_error, expected):
    assert server._load_error(_layer_with_errors(layer_error, provider_error)) == expected


def test_execute_sql_failure_names_the_missing_table(server, plugin_handlers, vector, monkeypatch):
    vlayer = _layer_with_errors("", "Referenced table missingtable in query not found!")
    vlayer.isValid.return_value = False
    monkeypatch.setattr(plugin_handlers.features, "QgsVectorLayer", lambda *a: vlayer)
    monkeypatch.setattr(server, "_check_virtual_layer", MagicMock())  # the definition is mocked

    with pytest.raises(plugin_handlers.base.CommandError, match="missingtable in query not found"):
        server.execute_sql("SELECT * FROM missingtable", layers=["lid"])


def test_save_project_failure_carries_project_error(server, project, CommandError):
    project.write.return_value = False
    project.error.return_value = "Unable to open file for writing"

    with pytest.raises(CommandError, match="Unable to open file for writing"):
        server.save_project("/ro/p.qgz")


def test_a_failed_save_keeps_the_project_file_name(server, project, CommandError):
    """write(path) adopts the path before writing, even when the write then fails."""
    project.fileName.return_value = "/home/me/p.qgz"
    project.write.return_value = False

    with pytest.raises(CommandError):
        server.save_project("/ro/p.qgz")

    project.setFileName.assert_called_with("/home/me/p.qgz")


def test_layout_export_failure_carries_exporter_message(
    server, project, plugin_handlers, monkeypatch, CommandError
):
    exporter = MagicMock()
    exporter.exportToPdf.return_value = "FileError"
    exporter.errorMessage.return_value = "Cannot write to /ro/out.pdf"
    exporter_cls = MagicMock(return_value=exporter)
    monkeypatch.setattr(plugin_handlers.layout, "QgsLayoutExporter", exporter_cls)

    with pytest.raises(CommandError, match=r"Cannot write to /ro/out\.pdf"):
        server.export_layout("L", "/ro/out.pdf")


def test_provider_write_failure_carries_the_providers_own_error(server, vector, CommandError):
    vector.isEditable.return_value = False  # the provider path
    dp = vector.dataProvider.return_value
    dp.addAttributes.return_value = False
    dp.hasErrors.return_value = True
    dp.errors.return_value = ["OGR error creating field f: read-only"]

    with pytest.raises(CommandError, match="OGR error creating field f: read-only"):
        server.add_field("lid", "f", "string")

    dp.clearErrors.assert_called_once()  # a stale error must not be blamed on this write


# --- silent fallbacks left from the review ----------------------------------------


def test_delete_features_refuses_fids_and_expression_together(server, vector, CommandError):
    """fids used to win silently, deleting a set the caller had not filtered."""
    with pytest.raises(CommandError, match="not both"):
        server.delete_features("lid", fids=[1, 2], expression='"a" = 1')

    vector.dataProvider.return_value.deleteFeatures.assert_not_called()


def test_identify_refuses_an_explicit_raster(server, vector, plugin_handlers):
    """An explicit raster id was skipped, answering "nothing here"."""
    vector.type.return_value = plugin_handlers.base.LAYER_RASTER

    with pytest.raises(plugin_handlers.base.WrongLayerType):
        server.identify_features([0.0, 0.0], layer_ids=["dem"])


def test_execute_sql_refuses_two_layers_with_one_name(
    server, project, plugin_handlers, monkeypatch, CommandError
):
    """Both register as one table name and the query reads either, unannounced."""
    layers = {}
    for lid in ("a", "b"):
        lyr = MagicMock()
        lyr.type.return_value = plugin_handlers.base.LAYER_VECTOR
        lyr.name.return_value = "roads"
        layers[lid] = lyr
    project.mapLayer.side_effect = layers.get

    with pytest.raises(CommandError, match="named 'roads'"):
        server.execute_sql("SELECT * FROM roads", layers=["a", "b"])


@pytest.mark.parametrize("valid", [True, False])
def test_added_layer_reports_its_crs_and_warns_without_one(
    server, plugin_handlers, monkeypatch, valid
):
    layer = MagicMock()
    layer.isValid.return_value = True
    layer.isSpatial.return_value = True
    layer.crs.return_value.isValid.return_value = valid
    layer.crs.return_value.authid.return_value = "EPSG:2154" if valid else ""
    monkeypatch.setattr(plugin_handlers.layers, "QgsRasterLayer", lambda *a: layer)

    result = server.add_raster_layer("/data/scan.tif")

    assert result["crs"] == ("EPSG:2154" if valid else "")
    assert ("warning" in result) is (not valid)


class FakeGroup:
    def __init__(self, name, *children):
        self._name, self._children = name, list(children)

    def name(self):
        return self._name

    def children(self):
        return self._children


@pytest.fixture
def tree(plugin_handlers, project, monkeypatch):
    monkeypatch.setattr(plugin_handlers.layers, "QgsLayerTreeGroup", FakeGroup)
    root = FakeGroup("", FakeGroup("roads"), FakeGroup("admin", FakeGroup("roads")))
    project.layerTreeRoot.return_value = root
    return root


def test_group_lookup_refuses_a_name_two_groups_share(server, tree, CommandError):
    """findGroup() took the first, so the layer went to whichever the tree listed first."""
    with pytest.raises(CommandError, match="2 groups are named 'roads'"):
        server._group(tree, "roads", "Group")


def test_group_lookup_finds_a_unique_nested_group(server, tree, CommandError):
    assert server._group(tree, "admin", "Group").name() == "admin"
    with pytest.raises(CommandError, match="Group not found: water"):
        server._group(tree, "water", "Group")


# --- execute_connection_sql -------------------------------------------------------


class FakeResult:
    def __init__(self, columns, rows):
        self._columns, self._rows = columns, list(rows)

    def columns(self):
        return self._columns

    def hasNextRow(self):
        return bool(self._rows)

    def nextRow(self):
        return self._rows.pop(0)


@pytest.fixture
def db(plugin_handlers, monkeypatch):
    class Server(plugin_handlers.connections.ConnectionHandlers, plugin_handlers.base.HandlerBase):
        LOG_TAG = "test"

    server = Server()
    conn = MagicMock()
    conn.capabilities.return_value = plugin_handlers.connections.CONN_CAP_EXECUTE_SQL
    monkeypatch.setattr(server, "_connection", lambda provider, name: conn)
    return server, conn


def test_connection_sql_names_its_columns(db):
    """Bare row lists left SELECT * output to positional guessing."""
    server, conn = db
    conn.execSql.return_value = FakeResult(["name", "pop"], [["a", 1], ["b", 2], ["c", 3]])

    result = server.execute_connection_sql("postgres", "db", "SELECT * FROM t", limit=2)

    assert result["columns"] == ["name", "pop"]
    assert result["rows"] == [["a", 1], ["b", 2]]
    assert result["truncated"] is True


def test_connection_sql_error_is_a_user_error(db, plugin_handlers, monkeypatch):
    server, conn = db

    class ConnError(Exception):
        pass

    monkeypatch.setattr(plugin_handlers.connections, "QgsProviderConnectionException", ConnError)
    conn.execSql.side_effect = ConnError("no such table: t")

    with pytest.raises(plugin_handlers.base.CommandError, match="SQL failed: no such table"):
        server.execute_connection_sql("postgres", "db", "SELECT * FROM t")


def test_bookmark_without_crs_uses_the_project_crs(server, project, plugin_handlers, monkeypatch):
    """EPSG:4326 was assumed, so projected coordinates made a bookmark off the globe."""
    monkeypatch.setattr(plugin_handlers.project, "QgsRectangle", MagicMock())
    project.crs.return_value.authid.return_value = "EPSG:2154"
    project.bookmarkManager.return_value.addBookmark.return_value = ("bm1", True)

    result = server.add_bookmark("site", 650000, 6860000, 651000, 6861000)

    assert result["crs"] == "EPSG:2154"


def test_bookmark_that_qgis_refuses_is_reported(server, project, plugin_handlers, monkeypatch):
    monkeypatch.setattr(plugin_handlers.project, "QgsRectangle", MagicMock())
    project.bookmarkManager.return_value.addBookmark.return_value = ("", False)

    with pytest.raises(plugin_handlers.base.CommandError, match="did not add bookmark"):
        server.add_bookmark("site", 0, 0, 1, 1)


def test_atlas_reconfigured_without_filter_or_sort_drops_them(server, project, vector, monkeypatch):
    """A second call without a filter kept the first call's, and count reflected it."""
    monkeypatch.setattr(server, "_check_filter_expression", lambda layer, expression: None)
    atlas = project.layoutManager.return_value.layoutByName.return_value.atlas.return_value
    atlas.setFilterExpression.return_value = (True, "")
    server.configure_atlas("L", "lid", filter_expression='"a" = 1', sort_expression='"a"')

    server.configure_atlas("L", "lid")

    assert atlas.setFilterFeatures.call_args_list[-1].args == (False,)
    assert atlas.setSortFeatures.call_args_list[-1].args == (False,)


def test_scalebar_takes_the_requested_size(server, project, plugin_handlers, monkeypatch):
    """width and height were accepted and ignored."""
    size = MagicMock(side_effect=lambda w, h: (w, h))
    monkeypatch.setattr(plugin_handlers.layout, "QgsLayoutSize", size)
    monkeypatch.setattr(plugin_handlers.layout, "QgsLayoutItemMap", type("Map", (), {}))
    bar_cls = MagicMock()
    bar_cls.return_value.style.return_value = "Single Box"
    monkeypatch.setattr(sys.modules["qgis.core"], "QgsLayoutItemScaleBar", bar_cls)

    server.add_layout_scalebar("L", width=80, height=20)

    bar_cls.return_value.attemptResize.assert_called_once_with((80, 20))


def test_a_missing_qml_file_is_a_command_error(server, vector, plugin_handlers, tmp_path):
    """OSError escaped as an internal error with a CRITICAL traceback in the QGIS log."""
    with pytest.raises(plugin_handlers.layers.CommandError, match="Cannot read QML file"):
        server.apply_style_qml("lid", path=str(tmp_path / "missing.qml"))


@pytest.fixture
def unavailable(vector, project):
    """A layer whose data source QGIS could not open; reading it would connect again (#97)."""
    vector.isValid.return_value = False
    vector.name.return_value = "roads"
    vector.source.return_value = "dbname=x"
    project.mapLayers.return_value = {"lid": vector}
    return vector


def test_unavailable_layer_is_listed_without_being_read(server, unavailable):
    assert server.get_layers()["layers"][0]["feature_count"] is None
    assert server.get_layer_info("lid")["feature_count"] is None

    unavailable.featureCount.assert_not_called()


@pytest.mark.parametrize(
    ("command", "args"),
    [
        ("get_layer_features", {}),
        ("delete_features", {"fids": [1]}),
        ("export_layer", {"output_path": "/tmp/x.gpkg"}),
        ("duplicate_layer", {}),
    ],
)
def test_unavailable_layer_is_refused_before_it_is_read(
    server, unavailable, CommandError, command, args
):
    with pytest.raises(CommandError, match="'roads' is unavailable"):
        getattr(server, command)("lid", **args)

    unavailable.featureCount.assert_not_called()
    unavailable.clone.assert_not_called()


def test_execute_sql_leaves_out_unavailable_layers(server, unavailable, CommandError):
    with pytest.raises(CommandError, match="No vector layers available"):
        server.execute_sql("SELECT 1")
    with pytest.raises(CommandError, match="'roads' is unavailable"):
        server.execute_sql("SELECT 1", layers=["lid"])


def test_identify_reports_an_unavailable_layer_as_skipped(server, project, unavailable):
    unavailable.id.return_value = "lid"
    node = MagicMock(**{"layer.return_value": unavailable, "isVisible.return_value": True})
    project.layerTreeRoot.return_value.findLayers.return_value = [node]

    result = server.identify_features([0.0, 0.0])

    assert result["skipped_layers"] == [{"layer_id": "lid", "reason": "data source unavailable"}]
    unavailable.getFeatures.assert_not_called()


@pytest.mark.parametrize("order", [("up", "down"), ("down", "up")])
def test_execute_sql_does_not_let_availability_pick_between_two_names(
    server, project, plugin_handlers, CommandError, order
):
    layers = {}
    for lid in order:
        layers[lid] = MagicMock(
            **{"name.return_value": "roads", "isValid.return_value": lid == "up"}
        )
        layers[lid].type.return_value = plugin_handlers.base.LAYER_VECTOR
    project.mapLayers.return_value = layers
    project.mapLayer.side_effect = layers.get

    with pytest.raises(CommandError, match="named 'roads'"):
        server.execute_sql("SELECT * FROM roads")


def _virtual_definition(query, *sources):
    definition = MagicMock()
    definition.query.return_value = query
    definition.sourceLayers.return_value = [
        MagicMock(**{"name.return_value": name, "provider.return_value": provider})
        for name, provider in sources
    ]
    return definition


def test_a_virtual_layer_runs_one_query_only(server, project, CommandError):
    project.mapLayers.return_value = {}
    server._check_virtual_layer(_virtual_definition("SELECT 1;", ("roads", "ogr")))
    with pytest.raises(CommandError, match="single SELECT"):
        server._check_virtual_layer(_virtual_definition("SELECT 1; DROP TABLE t"))


def test_a_layer_name_cannot_end_the_quoted_table_name(server, project, CommandError):
    """QGIS pastes the name between double quotes without escaping it."""
    project.mapLayers.return_value = {}
    with pytest.raises(CommandError, match="Rename it first"):
        server._check_virtual_layer(
            _virtual_definition("SELECT 1", ('a"; DROP TABLE t; --', "ogr"))
        )

    layer = MagicMock(**{"name.return_value": 'a"b', "id.return_value": "x"})
    project.mapLayers.return_value = {"x": layer}
    with pytest.raises(CommandError, match="rename that layer"):
        server._check_virtual_layer(_virtual_definition('SELECT * FROM "a""b"'))


def test_a_nested_virtual_layer_is_checked_too(server, project, monkeypatch):
    project.mapLayers.return_value = {}
    check = MagicMock()
    monkeypatch.setattr(server, "_check_virtual_uri", check)
    monkeypatch.setattr(type(server), "_check_virtual_uri", check)
    definition = _virtual_definition("SELECT 1", ("inner", "virtual"))
    server._check_virtual_layer(definition)
    check.assert_called_once_with(definition.sourceLayers.return_value[0].source.return_value)
