"""create_postgresql_connection handler against a stubbed qgis (no QGIS needed).

Regression for #37: the endpoint mode once passed the literal string "auth_config_id"
to QgsDataSourceUri.setConnection, which nothing short of a live database would catch.
"""

import types
from unittest.mock import MagicMock

import pytest


@pytest.fixture(scope="module")
def handlers(plugin_handlers):
    return plugin_handlers.connections


@pytest.fixture(scope="module")
def base(plugin_handlers):
    """handlers/base.py, home of the shared credentials guard."""
    return plugin_handlers.base


@pytest.fixture(scope="module")
def server_class(handlers, plugin_handlers):
    """The connections mixin combined with HandlerBase, for these tests only.

    Kept local: assigning it onto the shared handlers module, as this fixture
    used to, leaks a test-only class into every module that imports it.
    """

    class Server(handlers.ConnectionHandlers, plugin_handlers.base.HandlerBase):
        pass

    return Server


@pytest.fixture
def qgis(handlers, server_class):
    handlers.QgsApplication.authManager.return_value.configIds.return_value = ["authcfg1"]
    metadata = MagicMock()
    metadata.connections.return_value = {"taken": object()}
    handlers.QgsProviderRegistry.instance.return_value.providerMetadata.return_value = metadata
    uri = handlers.QgsDataSourceUri.return_value
    uri.reset_mock()
    return types.SimpleNamespace(
        server=server_class(), metadata=metadata, uri=uri, error=handlers.CommandError
    )


def test_endpoint_mode_passes_the_auth_config_id(handlers, qgis):
    result = qgis.server.create_postgresql_connection(
        name=" warehouse ",
        connection_mode="endpoint_using_auth_manager",
        host="db.example.test",
        port=5433,
        database="gis",
        auth_config_id="authcfg1",
        ssl_mode="verify_full",
    )
    qgis.uri.setConnection.assert_called_once_with(
        "db.example.test", "5433", "gis", "", "", handlers.URI_SSL_VERIFY_FULL, "authcfg1"
    )
    qgis.metadata.saveConnection.assert_called_once_with(
        qgis.metadata.createConnection.return_value, "warehouse"
    )
    assert result["name"] == "warehouse"
    assert result["port"] == 5433
    assert result["ssl_mode"] == "verify-full"
    assert "service" not in result


def test_service_only_mode_uses_the_service_overload(qgis):
    result = qgis.server.create_postgresql_connection(
        name="prod", connection_mode="service_only", service="prod_gis", database="override"
    )
    qgis.uri.setConnection.assert_called_once_with(
        "prod_gis", "override", "", "", qgis.uri.setConnection.call_args[0][4], ""
    )
    assert result["service"] == "prod_gis"
    assert result["database"] == "override"
    assert "auth_config_id" not in result and "port" not in result


def test_service_with_auth_manager_checks_the_config_exists(qgis):
    with pytest.raises(qgis.error, match="does not exist"):
        qgis.server.create_postgresql_connection(
            name="prod",
            connection_mode="service_using_auth_manager",
            service="prod_gis",
            auth_config_id="nope",
        )


@pytest.mark.parametrize(
    ("params", "message"),
    [
        ({"connection_mode": "magic"}, "Unknown connection mode"),
        ({"connection_mode": "service_only"}, "service is required"),
        (
            {"connection_mode": "service_using_auth_manager", "service": "s"},
            "auth_config_id is required",
        ),
        (
            {"connection_mode": "service_only", "service": "s", "auth_config_id": "authcfg1"},
            "not used by",
        ),
        ({"connection_mode": "service_only", "service": "s", "host": "h"}, "not used by"),
        (
            {"host": "h", "port": "abc", "database": "d", "auth_config_id": "authcfg1"},
            "port must be an integer",
        ),
        (
            {"host": "h", "port": 0, "database": "d", "auth_config_id": "authcfg1"},
            "port must be an integer",
        ),
        (
            {
                "host": "h",
                "port": 1,
                "database": "d",
                "auth_config_id": "authcfg1",
                "ssl_mode": "x",
            },
            "Unknown SSL",
        ),
    ],
)
def test_rejects_bad_parameters_before_touching_qgis(qgis, params, message):
    with pytest.raises(qgis.error, match=message):
        qgis.server.create_postgresql_connection(name="n", **params)
    qgis.uri.setConnection.assert_not_called()


def test_duplicate_name_and_connect_failure(qgis):
    with pytest.raises(qgis.error, match="already exists"):
        qgis.server.create_postgresql_connection(
            name="taken", connection_mode="service_only", service="s"
        )
    qgis.metadata.createConnection.side_effect = RuntimeError("boom")
    with pytest.raises(qgis.error, match=r"service 's'.*boom"):
        qgis.server.create_postgresql_connection(
            name="fresh", connection_mode="service_only", service="s"
        )
    qgis.metadata.saveConnection.assert_not_called()


def test_connection_test_never_opens_the_credentials_dialog(base, qgis):
    """QgsPostgresConn prompts on any libpq refusal; the quiet instance must be in place during the test."""
    seen = []

    def create_connection(*_):
        seen.append(base.QgsCredentials.instance())
        return MagicMock()

    qgis.metadata.createConnection.side_effect = create_connection
    qgis.server.create_postgresql_connection(
        name="fresh", connection_mode="service_only", service="s"
    )
    assert isinstance(seen[0], base._QuietCredentials)
    assert base.QgsCredentials.instance() == "gui-dialog"
    qgis.metadata.createConnection.side_effect = RuntimeError("refused")
    with pytest.raises(qgis.error, match="refused"):
        qgis.server.create_postgresql_connection(
            name="fresh", connection_mode="service_only", service="s"
        )
    assert base.QgsCredentials.instance() == "gui-dialog"


@pytest.mark.parametrize(
    ("uri", "expected"),
    [
        ("dbname='gis' password='secret' host=db", "dbname='gis' password=*** host=db"),
        (r"dbname='gis' password='se\'cret' host=db", "dbname='gis' password=*** host=db"),
        ('dbname="gis" password="se\\"cret"', 'dbname="gis" password=***'),
        ("host=db sslpassword=secret port=5432", "host=db sslpassword=*** port=5432"),
        ("host=db pwd=secret", "host=db pwd=***"),
        # A URL's userinfo (web/XYZ layer sources); a password may hold ':'.
        (
            "type=xyz&url=https://bob:s3:cr%2Ft@tiles.example.com/{z}/{x}/{y}.png",
            "type=xyz&url=https://bob:***@tiles.example.com/{z}/{x}/{y}.png",
        ),
        # A port, or an @ later in the path, is not a password.
        (
            "url=https://tiles.example.com:8080/{z}@2x.png",
            "url=https://tiles.example.com:8080/{z}@2x.png",
        ),
        ("url=https://bob@host/x", "url=https://bob@host/x"),
    ],
)
def test_redact_uri_leaves_no_secret_behind(server_class, uri, expected):
    """An escaped quote once ended the match early and leaked the tail of the value."""
    assert server_class._redact_uri(uri) == expected


@pytest.mark.parametrize(
    ("params", "geometry_column"),
    [({"geometry_column": "geom", "primary_key": "gid"}, "geom"), ({}, "detected")],
)
def test_table_layer_uri_names_the_geometry_column(handlers, qgis, params, geometry_column):
    """#53: tableUri() alone loaded PostGIS tables as geometryless layers."""
    conn = MagicMock()
    conn.providerKey.return_value = "postgres"
    conn.table.return_value.geometryColumn.return_value = "detected"
    qgis.server._connection = lambda *_: conn
    handlers.QgsVectorLayer.reset_mock()
    qgis.server.add_layer_from_connection(
        provider="postgres", connection="c", schema="admin", table="regions", **params
    )
    handlers.QgsDataSourceUri.assert_called_with(conn.tableUri.return_value)
    qgis.uri.setGeometryColumn.assert_called_once_with(geometry_column)
    if "primary_key" in params:
        qgis.uri.setKeyColumn.assert_called_once_with("gid")
    else:
        qgis.uri.setKeyColumn.assert_not_called()
    handlers.QgsVectorLayer.assert_called_once_with(
        qgis.uri.uri.return_value, "regions", "postgres"
    )


class _ConnectionRefused(Exception):
    """Stand-in for QgsProviderConnectionException (the stub's is not an exception class)."""


@pytest.fixture
def saved_connection(handlers, base, qgis, monkeypatch):
    """A saved connection whose every database call records the QgsCredentials instance."""
    monkeypatch.setattr(handlers, "QgsProviderConnectionException", _ConnectionRefused)
    seen = []

    def record(result=None):
        def call(*_args, **_kwargs):
            seen.append(base.QgsCredentials.instance())
            return result

        return call

    conn = MagicMock()
    conn.providerKey.return_value = "postgres"
    conn.capabilities.return_value = -1  # every capability bit set
    conn.schemas.side_effect = record([])
    conn.tables.side_effect = record([])
    conn.tableExists.side_effect = record(False)
    conn.table.side_effect = record(MagicMock())
    result = MagicMock()
    result.hasNextRow.return_value = False
    result.columns.return_value = []
    conn.execSql.side_effect = record(result)
    conn.createSqlVectorLayer.side_effect = record(MagicMock())
    qgis.server._connection = lambda *_: conn
    monkeypatch.setattr(handlers, "QgsVectorLayer", MagicMock(side_effect=record(MagicMock())))
    monkeypatch.setattr(handlers.QgsVectorLayerExporter, "exportLayer", record((0, "")))
    monkeypatch.setattr(handlers, "EXPORT_SUCCESS", 0)
    monkeypatch.setattr(qgis.server, "_get_vector_layer", lambda _id: MagicMock(), raising=False)
    monkeypatch.setattr(qgis.server, "_get_layer_type", lambda _layer: "vector", raising=False)
    return conn, seen


@pytest.mark.parametrize(
    ("command", "params"),
    [
        ("list_connection_tables", {"schema": "public"}),
        ("execute_connection_sql", {"sql": "SELECT 1"}),
        ("add_layer_from_connection", {"table": "roads"}),
        ("add_layer_from_connection", {"sql": "SELECT 1"}),
        ("import_layer_to_connection", {"layer_id": "l1", "table": "roads"}),
    ],
)
def test_saved_connections_never_open_the_credentials_dialog(
    base, qgis, saved_connection, command, params
):
    """#37 again: a stale saved password made libpq refuse, and QGIS opened a modal prompt."""
    _, seen = saved_connection
    getattr(qgis.server, command)(provider="postgres", connection="c", **params)
    assert seen, "the handler made no database call"
    assert all(isinstance(instance, base._QuietCredentials) for instance in seen)
    assert base.QgsCredentials.instance() == "gui-dialog"


def test_listing_tables_of_an_unreachable_database_is_a_command_error(qgis, saved_connection):
    conn, _ = saved_connection
    conn.tables.side_effect = _ConnectionRefused("Connection failed")
    with pytest.raises(qgis.error, match="Connection failed"):
        qgis.server.list_connection_tables(provider="postgres", connection="c", schema="public")


def test_get_layer_info_redacts_the_layer_source(plugin_handlers, monkeypatch):
    """A PostGIS layer added with an inline password must not hand it back."""
    layers = plugin_handlers.layers
    layer = MagicMock()
    layer.source.return_value = (
        "dbname='gis' host=db user='u' password='hunter2' table=\"public\".\"roads\""
    )
    layer.type.return_value = object()  # neither vector nor raster: only the common keys

    class Server(layers.LayerHandlers, plugin_handlers.base.HandlerBase):
        pass

    server = Server()
    monkeypatch.setattr(server, "_layer", lambda _id: layer)
    monkeypatch.setattr(server, "_get_layer_type", lambda _layer: "vector", raising=False)

    info = server.get_layer_info("roads")

    assert "hunter2" not in info["source"]
    assert "password=***" in info["source"] and "table=" in info["source"]


@pytest.mark.parametrize(
    ("source", "reads"),
    [
        ("roads", True),
        ("roads_staging", False),
        ('(select * from "public"."roads" where id > 2)', True),
        ("(select * from roads_staging)", False),
    ],
)
def test_only_the_table_itself_counts_as_read(handlers, server_class, monkeypatch, source, reads):
    uri = MagicMock()
    uri.table.return_value = source
    uri.schema.return_value = "public"
    monkeypatch.setattr(handlers, "QgsDataSourceUri", lambda _: uri)
    layer, conn = MagicMock(), MagicMock()
    layer.providerType.return_value = conn.providerKey.return_value = "postgres"

    assert server_class._reads_table(layer, conn, "public", "roads") is reads
