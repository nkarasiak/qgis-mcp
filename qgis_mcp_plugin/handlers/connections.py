"""Handlers for saved data source connections (the Browser panel entries).

Connection URIs are password-redacted before they leave the plugin, and
PostgreSQL connections are created from a QGIS Authentication Manager config id,
from the libpq service file (pg_service.conf), or both, never from a password.
"""

import contextlib
import os
import re
from typing import ClassVar

from qgis.core import (
    QgsAbstractDatabaseProviderConnection,
    QgsApplication,
    QgsDataSourceUri,
    QgsProject,
    QgsProviderConnectionException,
    QgsProviderRegistry,
    QgsVectorLayer,
    QgsVectorLayerExporter,
)

from ..compat import (
    CONN_CAP_EXECUTE_SQL,
    CONN_CAP_SCHEMAS,
    CONN_CAP_SQL_LAYERS,
    CONN_TABLE_ASPATIAL,
    CONN_TABLE_RASTER,
    CONN_TABLE_VECTOR,
    CONN_TABLE_VIEW,
    EXPORT_SUCCESS,
    URI_SSL_ALLOW,
    URI_SSL_DISABLE,
    URI_SSL_PREFER,
    URI_SSL_REQUIRE,
    URI_SSL_VERIFY_CA,
    URI_SSL_VERIFY_FULL,
)
from ..errors import CommandError
from ..registry import command


class ConnectionHandlers:
    """Saved data source connections - the Browser panel entries."""

    _CONN_TABLE_FLAG_NAMES: ClassVar[tuple] = (
        ("vector", CONN_TABLE_VECTOR),
        ("raster", CONN_TABLE_RASTER),
        ("view", CONN_TABLE_VIEW),
        ("aspatial", CONN_TABLE_ASPATIAL),
    )

    _POSTGRESQL_SSL_MODES: ClassVar[dict] = {
        "prefer": URI_SSL_PREFER,
        "disable": URI_SSL_DISABLE,
        "allow": URI_SSL_ALLOW,
        "require": URI_SSL_REQUIRE,
        "verify-ca": URI_SSL_VERIFY_CA,
        "verify-full": URI_SSL_VERIFY_FULL,
    }

    def _connection(self, provider, connection):
        """Look up a saved provider connection by name, or raise."""
        metadata = QgsProviderRegistry.instance().providerMetadata(provider)
        if metadata is None:
            raise CommandError(f"Unknown data provider: {provider!r}")
        try:
            connections = metadata.connections(False)
        except Exception as e:
            raise CommandError(f"Provider {provider!r} has no saved-connection support: {e}") from e
        if connection not in connections:
            raise CommandError(
                f"No saved {provider!r} connection named {connection!r} "
                f"(available: {sorted(connections)})"
            )
        return connections[connection]

    @command
    def list_connections(self, provider=None, **kwargs):
        """List saved data source connections (PostgreSQL, GeoPackage, ...)."""
        registry = QgsProviderRegistry.instance()
        providers = [provider] if provider else registry.providerList()
        entries = []
        for name in providers:
            metadata = registry.providerMetadata(name)
            if metadata is None:
                if provider:
                    raise CommandError(f"Unknown data provider: {name!r}")
                continue
            try:
                connections = metadata.connections(False)
            except Exception:
                connections = {}  # provider has no saved-connection support
            for conn_name, conn in connections.items():
                entry = {"provider": name, "name": conn_name}
                with contextlib.suppress(Exception):
                    entry["uri"] = self._redact_uri(conn.uri())
                entries.append(entry)
        return {"connections": entries, "count": len(entries)}

    # connection_mode -> (URI builder, the parameters that mode requires). `name` is always
    # required and the service modes take `database` as an optional override of the service
    # file's dbname. Builders are stored by name and resolved with getattr, like the tables
    # in the other handlers: a staticmethod object is not callable on Python 3.9.
    _POSTGRESQL_MODES: ClassVar[dict] = {
        "endpoint_using_auth_manager": (
            "_pg_endpoint_uri",
            ("host", "port", "database", "auth_config_id"),
        ),
        "service_using_auth_manager": ("_pg_service_uri", ("service", "auth_config_id")),
        "service_only": ("_pg_service_uri", ("service",)),
    }

    @staticmethod
    def _pg_endpoint_uri(uri, given, ssl_value):
        """Host and port endpoint, credentials from the Authentication Manager."""
        uri.setConnection(
            given["host"],
            given["port"],
            given["database"],
            "",
            "",
            ssl_value,
            given["auth_config_id"],
        )
        return f"{given['host']}:{given['port']}/{given['database']}"

    @staticmethod
    def _pg_service_uri(uri, given, ssl_value):
        """libpq service entry, optionally with an Authentication Manager config."""
        uri.setConnection(
            given["service"], given["database"], "", "", ssl_value, given["auth_config_id"]
        )
        return f"service {given['service']!r}"

    @classmethod
    def _probe_connection(cls, metadata, uri, target):
        """Open the connection *uri* and run one statement over it, or raise."""
        try:
            with cls._quiet_credentials():
                connection = metadata.createConnection(uri.uri(False), {})
                connection.executeSql("SELECT 1")
        except Exception as exc:
            raise CommandError(f"Failed to connect to PostgreSQL ({target}): {exc}") from exc
        return connection

    @command
    def create_postgresql_connection(
        self,
        name,
        connection_mode="endpoint_using_auth_manager",
        host=None,
        port=None,
        database=None,
        auth_config_id=None,
        ssl_mode="prefer",
        service=None,
        **kwargs,
    ):
        """Validate and persist a password-free PostgreSQL Browser connection.

        Credentials come from a QGIS Authentication Manager configuration, from the libpq
        service file (pg_service.conf), or both; a password is never accepted.
        `connection_mode` selects which parameters are required (`_POSTGRESQL_MODES`) and
        anything else that was passed is rejected rather than silently ignored.
        """
        builder, required = self._pick(self._POSTGRESQL_MODES, connection_mode, "connection mode")
        given = {
            "name": name,
            "host": host,
            "port": port,
            "database": database,
            "auth_config_id": auth_config_id,
            "service": service,
        }
        given = {key: "" if value is None else str(value).strip() for key, value in given.items()}
        for key in ("name", *required):
            if not given[key]:
                raise CommandError(f"{key} is required for connection_mode {connection_mode!r}")
        allowed = {"name", "database", *required}
        for key, value in given.items():
            if value and key not in allowed:
                raise CommandError(f"{key} is not used by connection_mode {connection_mode!r}")
        name, auth_config_id = given["name"], given["auth_config_id"]
        port_error = "PostgreSQL port must be an integer from 1 to 65535"
        if "port" in required:
            try:
                port = int(given["port"])
            except ValueError as exc:
                raise CommandError(port_error) from exc
            if not 1 <= port <= 65535:
                raise CommandError(port_error)
            given["port"] = str(port)

        normalized_ssl_mode = str(ssl_mode).strip().lower().replace("_", "-")
        ssl_value = self._pick(self._POSTGRESQL_SSL_MODES, normalized_ssl_mode, "SSL mode")

        if auth_config_id and auth_config_id not in QgsApplication.authManager().configIds():
            raise CommandError(f"Authentication configuration {auth_config_id!r} does not exist")

        metadata = QgsProviderRegistry.instance().providerMetadata("postgres")
        if metadata is None:
            raise CommandError("The PostgreSQL provider is not available in this QGIS installation")
        try:
            existing = metadata.connections(False)
        except Exception as exc:
            raise CommandError(f"PostgreSQL saved connections are unavailable: {exc}") from exc
        if name in existing:
            raise CommandError(f"A saved PostgreSQL connection named {name!r} already exists")

        uri = QgsDataSourceUri()
        target = getattr(self, builder)(uri, given, ssl_value)
        connection = self._probe_connection(metadata, uri, target)

        try:
            metadata.saveConnection(connection, name)
        except Exception as exc:
            raise CommandError(f"Failed to save connection {name!r}: {exc}") from exc
        details = {
            key: given[key]
            for key in ("host", "database", "auth_config_id", "service")
            if given[key]
        }
        if "port" in required:
            details["port"] = port
        return {
            "ok": True,
            "provider": "postgres",
            "name": name,
            "connection_mode": connection_mode,
            **details,
            "ssl_mode": normalized_ssl_mode,
            "validated": True,
        }

    @command
    def list_connection_tables(self, provider, connection, schema=None, **kwargs):
        """List schemas and tables reachable through a saved connection."""
        conn = self._connection(provider, connection)
        schemas = []
        if conn.capabilities() & CONN_CAP_SCHEMAS:
            with contextlib.suppress(Exception), self._quiet_credentials():
                schemas = list(conn.schemas())
        if schema is None and schemas:
            return {
                "provider": provider,
                "connection": connection,
                "schemas": schemas,
                "message": "Pass schema= to list the tables of one of these schemas",
            }

        try:
            with self._quiet_credentials():
                found = conn.tables(schema or "")
        except QgsProviderConnectionException as e:
            raise CommandError(f"Listing tables failed: {e}") from e
        tables = []
        for table in found:
            flags = table.flags()
            crs_list = []
            with contextlib.suppress(Exception):
                crs_list = [c.authid() for c in table.crsList() if c.authid()]
            tables.append(
                {
                    "name": table.tableName(),
                    "schema": table.schema() or None,
                    "geometry_column": table.geometryColumn() or None,
                    "primary_key": list(table.primaryKeyColumns()),
                    "comment": table.comment() or None,
                    "crs": crs_list,
                    "kinds": [name for name, flag in self._CONN_TABLE_FLAG_NAMES if flags & flag],
                }
            )
        return {
            "provider": provider,
            "connection": connection,
            "schema": schema,
            "schemas": schemas,
            "tables": tables,
            "count": len(tables),
        }

    @command
    def add_layer_from_connection(
        self,
        provider,
        connection,
        table=None,
        schema=None,
        sql=None,
        geometry_column=None,
        primary_key=None,
        name=None,
        **kwargs,
    ):
        """Load a connection table (or a SQL query against it) as a project layer."""
        conn = self._connection(provider, connection)
        with self._quiet_credentials():
            if sql:
                if not conn.capabilities() & CONN_CAP_SQL_LAYERS:
                    raise CommandError(
                        f"Provider {provider!r} cannot build layers from SQL queries"
                    )
                options = QgsAbstractDatabaseProviderConnection.SqlVectorLayerOptions()
                options.sql = sql
                options.layerName = name or "query"
                if geometry_column:
                    options.geometryColumn = geometry_column
                if primary_key:
                    options.primaryKeyColumns = [primary_key]
                layer = conn.createSqlVectorLayer(options)
            elif table:
                try:
                    uri = conn.tableUri(schema or "", table)
                except QgsProviderConnectionException as e:
                    raise CommandError(f"No table {table!r} in {connection!r}: {e}") from e
                if conn.providerKey() != "ogr":
                    # tableUri() names no geometry column, which the postgres provider
                    # reads as a geometryless table (#53). OGR uris are file paths.
                    ds_uri = QgsDataSourceUri(uri)
                    if not geometry_column:
                        with contextlib.suppress(Exception):
                            geometry_column = conn.table(schema or "", table).geometryColumn()
                    if geometry_column:
                        ds_uri.setGeometryColumn(geometry_column)
                    if primary_key:
                        ds_uri.setKeyColumn(primary_key)
                    uri = ds_uri.uri(False)
                layer = QgsVectorLayer(uri, name or table, conn.providerKey())
            else:
                raise CommandError("Either table or sql must be provided")

        if layer is None or not layer.isValid():
            target = f"query {sql!r}" if sql else f"table {table!r}"
            error = self._load_error(layer) if layer else ""
            raise CommandError(f"Failed to load {target} from {connection!r}{error}")

        QgsProject.instance().addMapLayer(layer)
        return {
            "id": layer.id(),
            "name": layer.name(),
            "type": self._get_layer_type(layer),
            "feature_count": layer.featureCount(),
            "crs": layer.crs().authid(),
        }

    @command
    def import_layer_to_connection(
        self, layer_id, provider, connection, table, schema=None, overwrite=False, **kwargs
    ):
        """Write a loaded vector layer into a database/GeoPackage connection."""
        layer = self._get_vector_layer(layer_id)
        conn = self._connection(provider, connection)
        provider_key = conn.providerKey()

        exists = False
        with contextlib.suppress(Exception), self._quiet_credentials():
            exists = conn.tableExists(schema or "", table)
        if exists and not overwrite:
            raise CommandError(
                f"Table {table!r} already exists in {connection!r}; "
                "pass overwrite=true to replace it"
            )

        if exists and self._reads_table(layer, conn, schema, table):
            raise CommandError(
                f"'{layer.name()}' is read from table {table!r} itself, and replacing the "
                "table would empty it first; write to another table"
            )

        if provider_key == "ogr":
            # GeoPackage-style connections: the URI is the container file and the
            # table name rides in the options.
            uri = conn.uri()
            options = {"layerName": table, "update": True, "overwrite": bool(overwrite)}
        else:
            ds_uri = QgsDataSourceUri(conn.uri())
            ds_uri.setDataSource(
                schema or "",
                table,
                "geom" if layer.isSpatial() else "",
            )
            uri = ds_uri.uri(False)
            options = {"overwrite": bool(overwrite)}

        with self._quiet_credentials():
            result, error = QgsVectorLayerExporter.exportLayer(
                layer, uri, provider_key, layer.crs(), False, options
            )
        if result != EXPORT_SUCCESS:
            raise CommandError(f"Import failed ({result}): {error}")
        return {
            "ok": True,
            "provider": provider,
            "connection": connection,
            "schema": schema,
            "table": table,
            "features": layer.featureCount(),
        }

    @classmethod
    def _reads_table(cls, layer, conn, schema, table):
        """Whether *layer* takes its features from *table* of *conn*."""
        if layer.providerType() != conn.providerKey():
            return False
        if layer.providerType() == "ogr":
            path, _, options = layer.source().partition("|")
            container = conn.uri().split("|", 1)[0]
            if not (os.path.exists(path) and os.path.exists(container)):
                return False
            if not os.path.samefile(path, container):
                return False
            # The filter comes last. A query layer holds its whole SQL there.
            chosen, _, subset = f"|{options}".partition("|subset=")
            if re.match(r"\s*(select|with)\b", subset, re.I):
                return cls._sql_names(subset, table)
            named = re.search(r"\|layername=([^|]*)", chosen)
            if named:
                name = named.group(1)
            else:
                # Without a name OGR reads the layer of that number, or the first.
                number = re.search(r"\|layerid=(\d+)", chosen)
                number = int(number.group(1)) if number else 0
                found = QgsProviderRegistry.instance().querySublayers(path)
                name = next(
                    (
                        s.name()
                        for s in found
                        if (s.providerKey(), s.layerNumber()) == ("ogr", number)
                    ),
                    table,  # unknown: refuse rather than empty it
                )
            return name.lower() == table.lower()
        mine, theirs = QgsDataSourceUri(layer.source()), QgsDataSourceUri(conn.uri())
        same_database = all(
            getattr(mine, part)() == getattr(theirs, part)()
            for part in ("host", "port", "database", "service")
        )
        same_schema = not schema or not mine.schema() or mine.schema() == schema
        if not (same_database and same_schema):
            return False
        # A query layer holds its SQL, in brackets, as the table.
        if mine.table().lstrip().startswith("("):
            return cls._sql_names(mine.table(), table)
        return mine.table() == table

    @staticmethod
    def _sql_names(sql, table):
        """Whether *sql* mentions *table* as a whole name, not as part of another."""
        return bool(re.search(rf"(?<!\w){re.escape(table)}(?!\w)", sql, re.I))

    @command
    def execute_connection_sql(self, provider, connection, sql, limit=100, **kwargs):
        """Run SQL directly on the database behind a saved connection."""
        conn = self._connection(provider, connection)
        if not conn.capabilities() & CONN_CAP_EXECUTE_SQL:
            raise CommandError(f"Provider {provider!r} cannot execute SQL")
        # execSql rather than executeSql: it also names the columns, which bare
        # row lists left to positional guessing (a SELECT * cannot be read).
        limit = int(limit)
        rows = []
        truncated = False
        with self._quiet_credentials():
            try:
                result = conn.execSql(sql)
            except QgsProviderConnectionException as e:
                # The database's own message, as a user error rather than a plugin bug.
                raise CommandError(f"SQL failed: {e}") from e
            while result.hasNextRow():
                if 0 <= limit <= len(rows):
                    truncated = True
                    break
                rows.append(result.nextRow())
        return {
            "columns": list(result.columns()),
            "rows": [[self._convert_attribute(v) for v in row] for row in rows],
            "count": len(rows),
            "truncated": truncated,
        }
