"""Requests QGIS drops or half-applies without a word, run on a real QGIS.

Each of these answered "ok" (or crashed QGIS 3) while the result was something
else: lost edits, an emptied table, a file with the wrong content.
"""

import contextlib
import os
import sqlite3
import sys
import uuid
from urllib.parse import quote

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from conftest import LIVE_PORT

from qgis_mcp.client import QgisMCPClient

FIELDS = [{"name": "n", "type": "integer"}, {"name": "s", "type": "string"}]


@pytest.fixture(scope="module")
def client():
    c = QgisMCPClient(port=LIVE_PORT)
    if not c.connect():
        pytest.skip(f"QGIS MCP Server is not running on localhost:{LIVE_PORT}")
    yield c
    c.disconnect()


@pytest.fixture
def qgis(client):
    """Call a command; its layers are removed afterwards."""
    before = _layer_ids(client)

    def call(command, **params):
        response = client.send_command(command, params, timeout=60)
        assert response["status"] == "success", response
        return response["result"]

    call.refused = lambda command, **params: _refused(client, command, params)
    yield call
    for layer_id in _layer_ids(client) - before:
        client.send_command("remove_layer", {"layer_id": layer_id})


def _layer_ids(client):
    layers = client.send_command("get_layers", {"limit": 1000})["result"]["layers"]
    return {layer["id"] for layer in layers}


def _refused(client, command, params):
    response = client.send_command(command, params, timeout=60)
    assert response["status"] == "error", response
    assert not response.get("internal"), response
    return response["message"]


def run(qgis, code):
    result = qgis("execute_code", code="from qgis.core import *\n" + code)
    assert result["executed"], result
    return result["stdout"].strip()


@pytest.fixture
def points(qgis):
    """Five points (n, n) with n 0..4 and s 'v0'..'v4'."""
    layer_id = qgis("create_memory_layer", name="points", geometry_type="Point", fields=FIELDS)[
        "id"
    ]
    features = [
        {"attributes": {"n": i, "s": f"v{i}"}, "geometry_wkt": f"POINT({i} {i})"} for i in range(5)
    ]
    qgis("add_features", layer_id=layer_id, features=features)
    return layer_id


def file_count(qgis, path):
    return int(run(qgis, f"print(QgsVectorLayer({str(path)!r}, 'q', 'ogr').featureCount())"))


# --- data loss --------------------------------------------------------------------


def test_two_updates_of_one_feature_are_both_kept(qgis, points):
    updates = [
        {"fid": 1, "attributes": {"n": 100}},
        {"fid": 1, "attributes": {"s": "zz"}},
    ]
    qgis("update_features", layer_id=points, updates=updates)

    first = qgis("get_layer_features", layer_id=points, limit=1)["features"][0]
    assert (first["n"], first["s"]) == (100, "zz")


@pytest.mark.parametrize("ext", ["gpkg", "shp", "geojson"])
def test_a_layer_is_not_exported_over_its_own_file(qgis, points, tmp_path, ext):
    path = str(tmp_path / f"own.{ext}")
    qgis("export_layer", layer_id=points, output_path=path)
    layer_id = qgis("add_vector_layer", path=path)["id"]

    message = qgis.refused(
        "export_layer", layer_id=layer_id, output_path=path, filter_expression='"n" > 1'
    )

    assert "is the source of" in message
    assert file_count(qgis, path) == 5


def make_two_tables(qgis, points, path):
    run(
        qgis,
        "import processing\n"
        f"a = QgsProject.instance().mapLayer({points!r})\n"
        "b = a.clone(); b.setName('second')\n"
        f"processing.run('native:package', {{'LAYERS': [a, b], 'OUTPUT': {path!r}}})",
    )


def test_a_geopackage_of_several_layers_is_neither_wiped_nor_half_loaded(qgis, points, tmp_path):
    path = str(tmp_path / "multi.gpkg")
    make_two_tables(qgis, points, path)

    assert "already holds 2 layers" in qgis.refused(
        "export_layer", layer_id=points, output_path=path
    )
    loaded = qgis("add_vector_layer", path=path)
    assert sorted(loaded["file_layers"]) == ["points", "second"]
    assert "file_layers" not in qgis("add_vector_layer", path=f"{path}|layername=second")


@pytest.mark.parametrize(
    "output, existing",
    [("t.shp", "t.dbf"), ("t.gpkg", "t.gpkg-journal")],
)
def test_a_new_file_does_not_take_over_its_companions(qgis, points, tmp_path, output, existing):
    (tmp_path / existing).write_bytes(b"someone's data")
    message = qgis.refused("export_layer", layer_id=points, output_path=str(tmp_path / output))
    assert existing in message
    assert (tmp_path / existing).read_bytes() == b"someone's data"
    assert not (tmp_path / output).exists()


def test_a_table_is_not_overwritten_with_itself(qgis, points, tmp_path):
    path = str(tmp_path / "db.gpkg")
    make_two_tables(qgis, points, path)
    saved = "m = QgsProviderRegistry.instance().providerMetadata('ogr')\n"
    # A name of its own: saving over a connection of the profile would lose it.
    name = f"mcp_live_{uuid.uuid4().hex[:8]}"
    run(qgis, saved + f"m.saveConnection(m.createConnection({path!r}, {{}}), {name!r})")
    target = {"provider": "ogr", "connection": name}
    try:
        table = qgis("add_layer_from_connection", table="second", **target)["id"]
        query = qgis("add_layer_from_connection", sql="select * from second where n > 2", **target)
        for layer_id in (table, query["id"]):
            message = qgis.refused(
                "import_layer_to_connection",
                layer_id=layer_id,
                table="second",
                overwrite=True,
                **target,
            )
            assert "read from table 'second' itself" in message
        assert file_count(qgis, f"{path}|layername=second") == 5

        # Another table is fine, and so is replacing it from a different one.
        for _ in range(2):
            qgis(
                "import_layer_to_connection",
                layer_id=query["id"],
                table="copy",
                overwrite=True,
                **target,
            )
        assert file_count(qgis, f"{path}|layername=copy") == 2

        # The bare path reads the first table, "points", filtered or not.
        bare = qgis("add_vector_layer", path=path)["id"]
        for expression in ("", '"n" > 2'):
            run(
                qgis,
                f"QgsProject.instance().mapLayer({bare!r}).setSubsetString({expression!r})",
            )
            message = qgis.refused(
                "import_layer_to_connection",
                layer_id=bare,
                table="points",
                overwrite=True,
                **target,
            )
            assert "read from table 'points' itself" in message
        assert file_count(qgis, f"{path}|layername=points") == 5
        qgis("import_layer_to_connection", layer_id=bare, table="copy", overwrite=True, **target)

        # A name inside a longer one is another table.
        qgis("import_layer_to_connection", layer_id=bare, table="copy_old", **target)
        longer = qgis("add_layer_from_connection", sql="select * from copy_old", **target)
        qgis(
            "import_layer_to_connection",
            layer_id=longer["id"],
            table="copy",
            overwrite=True,
            **target,
        )
        assert "No table" in qgis.refused("add_layer_from_connection", table="nope", **target)
        # This one crashed QGIS 3.
        assert "Failed to load" in qgis.refused(
            "add_layer_from_connection", sql="select * from nope", **target
        )
    finally:
        run(qgis, saved + f"m.deleteConnection({name!r})")


def test_a_failed_new_project_leaves_the_open_one_alone(qgis, points, tmp_path):
    message = qgis.refused("create_new_project", path=str(tmp_path / "missing" / "p.qgz"))

    assert "no writable folder" in message
    assert qgis("get_layer_features", layer_id=points)["feature_count"] == 5


def test_a_repeated_id_does_not_drop_a_layer(qgis, points):
    other = qgis("create_memory_layer", name="other", geometry_type="Point")["id"]

    for ids in ([points, other, other], []):
        assert "each of them once" in qgis.refused("set_layer_order", layer_ids=ids)
    assert run(qgis, f"print(QgsProject.instance().mapLayer({points!r}).isValid())") == "True"


# --- results that were not what was asked for -------------------------------------


def test_the_canvas_shows_edits_at_once(qgis, points):
    wait = (
        "from qgis.PyQt.QtCore import QEventLoop, QTimer\n"
        "loop = QEventLoop(); QTimer.singleShot(1500, loop.quit); loop.exec()"
    )

    def shot():
        run(qgis, wait)
        return qgis("get_canvas_screenshot")["base64_data"]

    qgis("set_canvas_extent", xmin=-5, ymin=-5, xmax=9, ymax=9)
    empty_spot = shot()
    qgis("add_features", layer_id=points, features=[{"geometry_wkt": "POINT(-2 6)"}])
    added = shot()
    qgis("delete_features", layer_id=points, fids=[1, 2, 3])

    assert added != empty_spot
    assert shot() != added


def test_memory_layer_fields_are_the_ones_asked_for(qgis):
    names = ["R&D", "x#1", "a+b", "50%25", "a:b"]
    fields = [{"name": name, "type": "float"} for name in names]
    layer_id = qgis("create_memory_layer", name="m", geometry_type="Point", fields=fields)["id"]

    code = f"fields = QgsProject.instance().mapLayer({layer_id!r}).fields()\n"
    assert run(qgis, code + "print(fields.names())") == str(names)
    assert run(qgis, code + "print({f.typeName() for f in fields})") == "{'double'}"


@pytest.mark.parametrize(
    ("params", "reason"),
    [
        ({"crs": "EPSG:999999"}, "Invalid CRS"),
        ({"fields": [{"name": "a", "type": "foo"}]}, "Unknown type 'foo'"),
        ({"fields": [{"name": "a"}]}, "expected 'name' and 'type'"),
        ({"fields": [{"name": "a", "type": "int"}] * 2}, "already a field named 'a'"),
    ],
)
def test_a_memory_layer_qgis_would_alter_is_refused(qgis, params, reason):
    assert reason in qgis.refused("create_memory_layer", name="m", geometry_type="Point", **params)


def test_a_tile_url_keeps_its_own_parameters(qgis):
    url = "http://localhost:1/vt?lyrs=s&x={x}&y={y}&z={z}"
    layer_id = qgis("add_web_layer", service="xyz", url=url + "&zmax=19")["id"]

    code = (
        "u = QgsDataSourceUri()\n"
        f"u.setEncodedUri(QgsProject.instance().mapLayer({layer_id!r}).source())\n"
        "print(u.param('url'), u.param('zmax'))"
    )
    assert run(qgis, code) == f"{url} 19"


def test_a_label_change_keeps_the_rest(qgis, points):
    qgis("set_layer_labeling", layer_id=points, field_name="s", color="#ff0000")
    assert qgis("set_layer_labeling", layer_id=points, font_size=20)["field_name"] == "s"

    labels = qgis("get_layer_labeling", layer_id=points)
    assert (labels["field_name"], labels["color"], labels["font_size"]) == ("s", "#ff0000", 20)


def test_a_field_name_the_format_cuts_is_reported(qgis, points, tmp_path):
    path = str(tmp_path / "s.shp")
    qgis("export_layer", layer_id=points, output_path=path)
    layer_id = qgis("add_vector_layer", path=path)["id"]

    result = qgis(
        "field_calculator", layer_id=layer_id, field_name="population_density", expression="1.5"
    )

    assert (result["field_name"], result["updated"], result["failed"]) == ("population", 5, 0)
    assert "stored 'population_density' as 'population'" in result["warning"]


def test_statistics_and_expressions_return_plain_values(qgis):
    layer_id = qgis(
        "create_memory_layer",
        name="d",
        geometry_type="NoGeometry",
        fields=[{"name": "d", "type": "date"}],
    )["id"]
    features = [{"attributes": {"d": "2024-01-02"}}, {"attributes": None}]
    qgis("add_features", layer_id=layer_id, features=features)

    stats = qgis("get_field_statistics", layer_id=layer_id, field_name="d")
    assert (stats["distinct_values"], stats["has_null"]) == (["2024-01-02"], True)
    value = qgis("evaluate_expression", expression="array(1, 'a', to_date('2024-01-02'))")
    assert value["result"] == [1, "a", "2024-01-02"]


def test_an_empty_layer_has_no_extent(qgis):
    layer_id = qgis("create_memory_layer", name="e", geometry_type="Point")["id"]

    assert set(qgis("get_layer_info", layer_id=layer_id)["extent"].values()) == {None}
    assert "no features" in qgis.refused("zoom_to_layer", layer_id=layer_id)


def test_a_point_at_the_origin_is_an_extent(qgis):
    layer_id = qgis("create_memory_layer", name="o", geometry_type="Point")["id"]
    qgis("add_features", layer_id=layer_id, features=[{"geometry_wkt": "POINT(0 0)"}])

    assert set(qgis("get_layer_info", layer_id=layer_id)["extent"].values()) == {0}


def test_a_layout_file_is_what_its_name_says(qgis, tmp_path):
    qgis("create_layout", name="mcp_live")
    try:
        path = tmp_path / "m.png"
        qgis("set_canvas_extent", xmin=0, ymin=0, xmax=10, ymax=10)
        qgis("add_layout_map", layout_name="mcp_live", x=10, y=10, width=50, height=50)
        qgis("export_layout", layout_name="mcp_live", path=str(path), dpi=50)
        assert path.read_bytes().startswith(b"\x89PNG")

        layout = {"layout_name": "mcp_live"}
        for command, params, reason in (
            ("export_layout", {"path": str(path), "format": "pdf"}, "does not match"),
            ("export_layout", {"path": str(path), "dpi": 0}, "dpi must be above 0"),
            ("add_layout_scalebar", {"style": "Fancy"}, "Unknown scale bar style"),
            ("add_layout_picture", {"path": "/none.png"}, "No readable picture"),
            ("add_layout_label", {"text": "x", "color": "nocolor"}, "Not a color"),
        ):
            assert reason in qgis.refused(command, **layout, **params)
    finally:
        qgis("remove_layout", layout_name="mcp_live")


# --- values QGIS takes and then ignores -------------------------------------------


@pytest.mark.parametrize(
    ("command", "params", "reason"),
    [
        ("set_layer_property", {"property": "opacity", "value": "50"}, "from 0 to 1"),
        ("set_layer_labeling", {"field_name": "nope"}, "Field not found"),
        ("set_layer_labeling", {"field_name": "s", "color": "nocolor"}, "Not a color"),
        ("set_layer_style", {"style_type": "graduated", "field": "s"}, "numeric field"),
        ("set_layer_style", {"style_type": "graduated", "field": "n", "classes": 0}, "1 or more"),
        ("add_field", {"field_name": "n", "field_type": "int"}, "already has a field"),
        ("get_layer_features", {"limit": -1}, "0 or more"),
        ("export_layer", {"output_path": "/tmp/x.gpkg", "target_crs": "EPSG:999999"}, "Invalid"),
    ],
)
def test_a_value_qgis_would_ignore_is_refused(qgis, points, command, params, reason):
    assert reason in qgis.refused(command, layer_id=points, **params)


def test_a_table_cannot_be_styled(qgis):
    layer_id = qgis("create_memory_layer", name="t", geometry_type="NoGeometry", fields=FIELDS)[
        "id"
    ]
    assert "no geometry" in qgis.refused(
        "set_layer_style", layer_id=layer_id, style_type="categorized", field="s"
    )


def test_selecting_a_missing_feature_says_so(qgis, points):
    result = qgis("select_features", layer_id=points, fids=[1, 999])

    assert result == {"selected": 1, "missing_fids": [999]}


def test_showing_a_layer_in_a_hidden_group_says_so(qgis, points):
    qgis("create_layer_group", name="mcp_live_group")
    qgis("move_layer_to_group", layer_id=points, group_name="mcp_live_group")
    group = "g = QgsProject.instance().layerTreeRoot().findGroup('mcp_live_group')\n"
    try:
        run(qgis, group + "g.setItemVisibilityChecked(False)")
        assert (
            "hidden group" in qgis("set_layer_visibility", layer_id=points, visible=True)["warning"]
        )
        run(qgis, group + "g.setItemVisibilityChecked(True)")
        assert qgis("set_layer_visibility", layer_id=points, visible=True) == {"visible": True}
    finally:
        qgis("remove_layer", layer_id=points)
        run(qgis, group + "g.parent().removeChildNode(g)")


UNAVAILABLE_LAYER = """
import builtins
class Prompts(QgsCredentials):
    count = 0
    def request(self, realm, username, password, message):
        Prompts.count += 1
        return False, username, password
    def requestMasterPassword(self, password, stored):
        return False, password
builtins.mcp_prompts = (QgsCredentials.instance(), Prompts())
builtins.mcp_prompts[1].setInstance(builtins.mcp_prompts[1])
uri = "dbname='x' host=127.0.0.1 port=1 user='u' password='p' key='id' type=Point "
uri += 'table="public"."t" (geom)'
layer = QgsVectorLayer(uri, "mcp_unavailable", "postgres")
Prompts.count = 0
QgsProject.instance().addMapLayer(layer)
print(layer.id())
"""


@pytest.fixture
def unavailable(qgis):
    """A PostgreSQL layer nothing answers for, and the count of password prompts since."""
    layer_id = run(qgis, UNAVAILABLE_LAYER)
    try:
        yield (
            layer_id,
            lambda: run(qgis, "import builtins\nprint(builtins.mcp_prompts[1].count)"),
        )
    finally:
        run(
            qgis,
            "import builtins\nprevious, mine = builtins.mcp_prompts\n"
            "mine.setInstance(previous)\ndel builtins.mcp_prompts",
        )


def test_an_unavailable_layer_never_asks_for_a_password(qgis, points, unavailable, tmp_path):
    """Reading it reconnects; in a QGIS window that is a modal dialog that blocks QGIS (#97)."""
    lid, prompts = unavailable
    listed = {lyr["id"]: lyr for lyr in qgis("get_layers", limit=1000)["layers"]}
    assert listed[lid]["feature_count"] is None
    assert listed[points]["feature_count"] == 5
    info = qgis("get_layer_info", layer_id=lid)
    assert (info["is_valid"], info["feature_count"]) == (False, None)

    output = tmp_path / "x.gpkg"
    for command, params in {
        "get_layer_features": {},
        "delete_features": {"fids": [1]},
        "add_features": {"features": [{"attributes": {}, "geometry_wkt": "POINT(0 0)"}]},
        "field_calculator": {"field_name": "a", "expression": "1"},
        "export_layer": {"output_path": str(output)},
        "duplicate_layer": {},
    }.items():
        message = qgis.refused(command, layer_id=lid, **params)
        assert "'mcp_unavailable' is unavailable" in message, command
    assert not output.exists()
    rows = qgis("execute_sql", query="SELECT count(*) AS c FROM points")["rows"]
    assert rows == [{"c": 5}]
    identified = qgis("identify_features", point=[1, 1], tolerance=0.1)
    assert {"layer_id": lid, "reason": "data source unavailable"} in identified["skipped_layers"]

    assert prompts() == "0"


@pytest.fixture
def other_db(tmp_path):
    """A SQLite file no layer uses, and SQL that would change it."""
    path = str(tmp_path / "other.db")
    with contextlib.closing(sqlite3.connect(path)) as db:
        db.execute("CREATE TABLE t (n INTEGER)")
        db.execute("INSERT INTO t VALUES (3)")
        db.commit()
    yield f"ATTACH DATABASE '{path}' AS z; UPDATE z.t SET n = 99"
    with contextlib.closing(sqlite3.connect(path)) as db:
        assert db.execute("SELECT n FROM t").fetchone() == (3,)


def test_a_virtual_layer_query_is_one_statement(qgis, points, other_db):
    query = "SELECT n FROM points; " + other_db
    for as_layer in (False, True):
        message = qgis.refused("execute_sql", query=query, layers=[points], as_layer=as_layer)
        assert "single SELECT" in message

    uri = "?query=" + quote(query)
    nested = (
        "?layer=virtual:" + quote(uri, safe="") + ":inner:&query=" + quote("SELECT * FROM inner")
    )
    for path in (uri, nested):
        for command in ("add_vector_layer", "add_raster_layer"):
            message = qgis.refused(command, path=path, provider="virtual")
            assert "single SELECT" in message

    rows = qgis("execute_sql", query="SELECT ';' AS s, n FROM points; -- end", layers=[points])
    assert rows["count"] == 5
    uri = "?query=" + quote("SELECT 1 AS a")
    assert qgis("add_vector_layer", path=uri, provider="virtual", name="one")["feature_count"] == 1


def test_a_layer_name_is_not_run_as_sql(qgis, points, other_db):
    name = f'x"; {other_db}; --'
    odd = qgis("create_memory_layer", name=name, geometry_type="Point", fields=FIELDS)["id"]
    message = qgis.refused("execute_sql", query="SELECT 1 AS a", layers=[odd])
    assert "Rename it first" in message
    for table in ('"' + name.replace('"', '""') + '"', f"[{name}]"):
        message = qgis.refused("execute_sql", query=f"SELECT * FROM {table}", layers=[points])
        assert "rename that layer" in message
