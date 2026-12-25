"""Lookups and conversions shared by every handler group.

Mixed into ``QgisMCPServer`` last, so the domain mixins can rely on these
without importing each other.
"""

import contextlib
import math
import os
import re

from qgis.core import (
    QgsCoordinateReferenceSystem,
    QgsCredentials,
    QgsExpression,
    QgsExpressionContext,
    QgsExpressionContextUtils,
    QgsProject,
    QgsProviderRegistry,
)
from qgis.PyQt.QtCore import QTimer, QUrl, QVariant
from qgis.PyQt.QtGui import QColor
from qgis.PyQt.QtWidgets import QApplication

from ..compat import LAYER_RASTER, LAYER_VECTOR
from ..errors import CommandError, LayerNotFound, WrongLayerType
from ..wire import sql_refusal, zip_strict


def _mentions(value, names):
    """Whether *value* (a processing parameter, possibly nested) is one of *names*."""
    if isinstance(value, str):
        return value in names
    if isinstance(value, dict):
        return any(_mentions(v, names) for v in value.values())
    if isinstance(value, (list, tuple)):
        return any(_mentions(v, names) for v in value)
    return False


class _QuietCredentials(QgsCredentials):
    """Refuse every credential request instead of opening the Enter Credentials dialog."""

    def request(self, realm, username, password, message=""):
        return False, username, password

    def requestMasterPassword(self, password, stored=False):
        return False, password


class HandlerBase:
    """Layer lookup and value conversion used by every other mixin."""

    # Data source URIs carry saved credentials; never hand those to a client.
    # A quoted value may contain a backslash-escaped quote, so the quoted branches
    # consume escape pairs rather than stopping at the first inner quote. libpq
    # `sslpassword` is spelled out because \b never falls inside a longer word.
    _URI_SECRET_RE = re.compile(
        r"\b(sslpassword|password|pass|pwd)="
        r"('(?:\\.|[^'\\])*'|\"(?:\\.|[^\"\\])*\"|\S*)",
        re.IGNORECASE,
    )
    # A URL's own user:password@ (web and XYZ layer sources). The userinfo ends
    # at the first @ and cannot hold a raw / ? # (RFC 3986: those are %-encoded),
    # so an @ later in the path - "@2x.png" tiles - is left alone.
    _URL_USERINFO_RE = re.compile(r"(://[^/?#\s:@'\"]+):[^@/?#\s'\"]*@")

    @classmethod
    def _redact_uri(cls, uri):
        """*uri* with every password replaced by ``***``.

        Used on connection URIs and layer sources before they leave the plugin,
        and by ``_dispatch`` on every error message and its log line.
        """
        redacted = cls._URI_SECRET_RE.sub(r"\1=***", uri or "")
        return cls._URL_USERINFO_RE.sub(r"\1:***@", redacted)

    @staticmethod
    @contextlib.contextmanager
    def _quiet_credentials():
        """Answer credential requests with "no" for the duration of the block.

        QgsPostgresConn asks QgsCredentials for a username and password whenever
        libpq refuses a connection (a stale saved password, a server that is
        down). In the GUI that is a modal dialog, which stalls the event loop
        this server runs on until someone clicks Cancel (#37), so every call that
        may open a database connection goes in here: saved-connection
        operations, layer loads, project reads.
        """
        previous = QgsCredentials.instance()
        quiet = _QuietCredentials()
        quiet.setInstance(quiet)
        try:
            yield
        finally:
            quiet.setInstance(previous)

    # Without a QGIS window there is no iface (QgisMCPServer's default, PyQGIS
    # offscreen). A command that has already changed the project must not then
    # fail on refreshing a view that doesn't exist: the caller would read the
    # error as "nothing happened" and retry.
    def _refresh_canvas(self):
        """Redraw the map canvas, when there is one."""
        if getattr(self, "iface", None) is not None:
            self.iface.mapCanvas().refresh()

    def _refresh_symbology(self, layer_id):
        """Redraw a layer's legend in the Layers panel, when there is one."""
        if getattr(self, "iface", None) is not None:
            self.iface.layerTreeView().refreshLayerSymbology(layer_id)

    def _refuse_while_jobs_run(self, action, layer=None):
        """Raise if a background processing job is running that *action* would pull the rug from.

        A job's QgsProcessingAlgRunnerTask declares no dependent layers, so
        QGIS lets the project change under it: the worker thread can be reading
        a layer the main thread deletes, and a job with load_results adds its
        outputs to whatever project is open when it ends. With *layer*, only
        jobs whose parameters name it (id, name or source) count.
        """
        running = [j for j in getattr(self, "_jobs", {}).values() if j["state"] == "running"]
        if layer is not None:
            names = {layer.id(), layer.name(), layer.source()}
            running = [j for j in running if _mentions(j.get("parameters"), names)]
        if running:
            ids = ", ".join(j["id"] for j in running)
            raise CommandError(
                f"Cannot {action} while background processing job(s) {ids} "
                f"{'use it' if layer is not None else 'run'}: wait for them "
                "(get_processing_job) or cancel_processing_job first"
            )

    @classmethod
    def _read_project(cls, path):
        """``QgsProject.read(path)``, never blocked on the unavailable-layers dialog.

        When a layer's source is missing, QGIS opens its modal "Handle
        Unavailable Layers" dialog inside read() and waits there for someone to
        close it: over the socket, until the client gives up. The dialog is
        dismissed as soon as it opens, which keeps those layers in the project
        as unavailable (its "Keep Unavailable Layers"), and returns their names
        so the caller can report them.

        A database layer whose saved password went stale would otherwise open
        the modal Enter Credentials dialog first (#37); refused, it loads as
        unavailable and is reported with the rest.
        """
        timer = QTimer()
        timer.timeout.connect(cls._dismiss_unavailable_layers_dialog)
        timer.start(50)  # fires in the dialog's own event loop
        try:
            project = QgsProject.instance()
            with cls._quiet_credentials():
                if not project.read(path):
                    return False, []
        finally:
            timer.stop()
        return True, [lyr.name() for lyr in project.mapLayers().values() if not lyr.isValid()]

    @staticmethod
    def _dismiss_unavailable_layers_dialog():
        dialog = QApplication.activeModalWidget()
        if dialog is not None and dialog.metaObject().className() == "QgsHandleBadLayers":
            dialog.reject()

    @staticmethod
    def _layer(layer_id):
        """The project layer with *layer_id*, or raise :class:`LayerNotFound`.

        Every handler that takes a ``layer_id`` needs exactly this lookup, and
        it used to be open-coded in a dozen of them: a ``mapLayers()``
        membership test, a raise, and a ``mapLayer()`` call, with the wording of
        the error drifting between sites.
        """
        layer = QgsProject.instance().mapLayer(layer_id)
        if layer is None:
            raise LayerNotFound(layer_id)
        return layer

    @staticmethod
    def _require_available(layer):
        """*layer*, or raise when QGIS could not open its data source.

        Such a layer stays in the project, and reading it makes the provider
        connect again: a PostgreSQL one then blocks until the connection times
        out and, in a QGIS window, on the modal credentials dialog (#97).
        """
        if not layer.isValid():
            raise CommandError(
                f"'{layer.name()}' is unavailable: QGIS could not open its data source. "
                "Once the source is reachable again, reload the project"
            )
        return layer

    @classmethod
    def _get_vector_layer(cls, layer_id):
        """The layer with *layer_id*, or raise unless it is a readable vector layer."""
        layer = cls._layer(layer_id)
        if layer.type() != LAYER_VECTOR:
            raise WrongLayerType(f"Not a vector layer: {layer_id}")
        return cls._require_available(layer)

    @classmethod
    def _get_writable_vector_layer(cls, layer_id):
        """The vector layer with *layer_id*, or raise if the user made it read-only.

        Without an edit session, writes go straight to the data provider, which
        knows nothing of the layer's read-only flag (Project Properties > Data
        Sources); start_editing refuses such a layer, and so must every write.
        """
        layer = cls._get_vector_layer(layer_id)
        if layer.readOnly():
            raise CommandError(
                f"'{layer.name()}' is read-only in this project (Project Properties > "
                "Data Sources); clear that flag to change it"
            )
        return layer

    @classmethod
    def _get_raster_layer(cls, layer_id):
        """The layer with *layer_id*, or raise unless it is a readable raster layer."""
        layer = cls._layer(layer_id)
        if layer.type() != LAYER_RASTER:
            raise WrongLayerType(f"Not a raster layer: {layer_id}")
        return cls._require_available(layer)

    @staticmethod
    def _parse_crs(crs):
        """The CRS *crs* names, or raise - an invalid one would transform nothing."""
        parsed = QgsCoordinateReferenceSystem(crs)
        if not parsed.isValid():
            raise CommandError(f"Invalid CRS: {crs}")
        return parsed

    @staticmethod
    def _parse_color(color):
        """The QColor *color* names, or raise - an invalid one is drawn black."""
        parsed = QColor(color)
        if not parsed.isValid():
            raise CommandError(f"Not a color: {color!r}. Use a name or #rrggbb")
        return parsed

    @staticmethod
    def _extent_dict(layer):
        """The bounds of *layer*, all None when it has no features.

        Test the bounds themselves: QgsRectangle.isEmpty() is also true for the
        zero-area extent of a single-point layer, which is a real extent.
        """
        extent = layer.extent()
        bounds = (extent.xMinimum(), extent.yMinimum(), extent.xMaximum(), extent.yMaximum())
        if not any(bounds):
            # Older QGIS calls this null, whether it stands for no features or
            # for a point at the origin.
            empty = layer.type() != LAYER_VECTOR or not any(
                f.hasGeometry() for f in layer.getFeatures()
            )
        else:
            empty = extent.isNull() or not all(math.isfinite(b) for b in bounds)
        if empty:
            bounds = (None,) * 4
        return dict(zip_strict(("xmin", "ymin", "xmax", "ymax"), bounds))

    @staticmethod
    def _sublayer_names(path):
        """The distinct layer names in the file *path*, [] when QGIS lists none."""
        found = QgsProviderRegistry.instance().querySublayers(path)
        return list(dict.fromkeys(s.name() for s in found))

    @classmethod
    def _check_output_file(cls, path, *inputs):
        """Refuse an output file whose replacement would destroy other data.

        QGIS replaces the whole file: writing one layer to a GeoPackage deletes
        its other tables, and writing a layer over its own source leaves
        whatever could be read while it was being replaced. A new .shp or .gpkg
        also replaces or deletes files left under the names that go with it.
        """
        if not path:
            return
        if not os.path.isfile(path):
            stem, ext = os.path.splitext(path)
            companions = []
            if ext.lower() == ".shp":
                companions = [stem + e for e in (".dbf", ".shx", ".prj", ".cpg", ".qix")]
            elif ext.lower() == ".gpkg":
                companions = [path + "-journal", path + "-wal"]
            found = [os.path.basename(f) for f in companions if os.path.exists(f)]
            if found:
                raise CommandError(
                    f"{path} does not exist, but writing it would replace or delete "
                    f"{', '.join(found)}; write to another name"
                )
            return
        for layer in inputs:
            source = layer.source().split("|", 1)[0]
            if os.path.exists(source) and os.path.samefile(source, path):
                raise CommandError(
                    f"{path} is the source of '{layer.name()}'; write to another file"
                )
        names = cls._sublayer_names(path)
        if len(names) > 1:
            raise CommandError(
                f"{path} already holds {len(names)} layers ({', '.join(names[:10])}), and "
                "writing to it would delete them all; write to another file"
            )

    @classmethod
    def _check_virtual_layer(cls, definition):
        """Refuse a virtual layer whose SQL would run more than its one query.

        QGIS builds a script from the query and the table names, escaping neither.
        """
        names = [source.name() for source in definition.sourceLayers()]
        for name in names:
            if '"' in name:
                raise CommandError(
                    f"A layer with a double quote in its name cannot be queried: {name!r}. "
                    "Rename it first"
                )
        unsafe = any(
            '"' in lyr.name() or '"' in lyr.id()
            for lyr in QgsProject.instance().mapLayers().values()
        )
        refusal = sql_refusal(definition.query(), unsafe)
        if refusal:
            raise CommandError(refusal)
        for source in definition.sourceLayers():
            if source.provider().strip().lower() == "virtual":
                cls._check_virtual_uri(source.source())

    @classmethod
    def _check_virtual_uri(cls, uri):
        from qgis.core import QgsVirtualLayerDefinition

        # Decoded the way the provider does it.
        url = QUrl.fromEncoded(uri.encode("utf-8"))
        cls._check_virtual_layer(QgsVirtualLayerDefinition.fromUrl(url))

    @staticmethod
    def _error_text(error):
        """A QgsError as text. summary() of an empty one crashes QGIS 3."""
        return "" if error.isEmpty() else str(error.summary()).strip()

    @classmethod
    def _load_error(cls, layer):
        """Why *layer* is invalid, as a message suffix ("" when QGIS says nothing).

        GDAL puts the reason on the layer, the virtual provider on its provider
        ("Referenced table x in query not found!"); OGR on neither.
        """
        reasons = [cls._error_text(layer.error())]
        provider = layer.dataProvider()
        if provider is not None:
            reasons.append(cls._error_text(provider.error()))
        reasons = [r for r in dict.fromkeys(reasons) if r]
        return f": {'; '.join(reasons)}" if reasons else ""

    @staticmethod
    def _provider_error(provider):
        """A data provider's recorded errors, as a message suffix.

        The list accumulates across calls, so callers clear it before the write
        whose failure this describes.
        """
        errors = [str(e) for e in provider.errors()] if provider.hasErrors() else []
        return f": {'; '.join(errors)}" if errors else ""

    @staticmethod
    def _check_filter_expression(layer, expression):
        """Raise unless *expression* parses and prepares against *layer*.

        A filter that fails to parse, or names a field the layer lacks, matches
        nothing without raising - so "0 features" reads as a real answer when
        the filter never ran.
        """
        expr = QgsExpression(expression)
        if expr.hasParserError():
            raise CommandError(f"Expression parse error: {expr.parserErrorString()}")
        context = QgsExpressionContext(QgsExpressionContextUtils.globalProjectLayerScopes(layer))
        if not expr.prepare(context) or expr.hasEvalError():
            raise CommandError(f"Expression error: {expr.evalErrorString()}")

    @staticmethod
    def _pick(mapping, key, label):
        try:
            return mapping[key]
        except KeyError:
            raise CommandError(f"Unknown {label}: {key!r}. Use one of {sorted(mapping)}") from None

    def _is_visible(self, project, layer_id):
        """Visibility of a layer in the layer tree.

        Non-spatial tables (attribute-only tables, e.g. GeoPackage tables used by QGIS relations)
        live in the project but have no node in the layer tree, so findLayer() returns None.
        Treat them as not visible instead of raising AttributeError.
        """
        node = project.layerTreeRoot().findLayer(layer_id)
        return node.isVisible() if node is not None else False

    def _get_layer_type(self, layer):
        if layer.type() == LAYER_VECTOR:
            return f"vector_{layer.geometryType()}"
        elif layer.type() == LAYER_RASTER:
            return "raster"
        else:
            return str(layer.type())

    @staticmethod
    def _is_null(value):
        """Whether an attribute value is NULL (a null QVariant on QGIS 3, None on 4)."""
        return value is None or (isinstance(value, QVariant) and value.isNull())

    def _convert_attribute(self, value):
        """Convert a QVariant / Qt / Python attribute value to a JSON-serializable type.

        PyQGIS hands back Qt date types unwrapped, so the date branch has to run on
        the bare value, not only inside the QVariant case. A value that reaches
        str() unconverted comes out as a PyQt repr, not a date.
        """
        if isinstance(value, QVariant):
            if value.isNull():
                return None
            value = value.value()
        # Tuple form, not `int | float | ...`: PEP 604 unions in isinstance need
        # Python 3.10, and QGIS ships 3.9 well past 3.28 (3.42 still does). The
        # union form raises TypeError there, which broke every feature read.
        if isinstance(value, (int, float, str, bool, type(None))):
            return value
        if isinstance(value, (list, tuple)):
            return [self._convert_attribute(v) for v in value]
        if isinstance(value, dict):
            return {str(k): self._convert_attribute(v) for k, v in value.items()}
        if hasattr(value, "asWkt"):  # QgsGeometry
            return value.asWkt()
        # Binary (a GeoPackage geometry in a SQL result) as hex, like PostGIS.
        if type(value).__name__ in ("QByteArray", "bytes", "bytearray"):
            return bytes(value).hex()
        for to_py in ("toPyDateTime", "toPyDate", "toPyTime"):
            if hasattr(value, to_py):
                value = getattr(value, to_py)()
                break
        if hasattr(value, "isoformat"):
            return value.isoformat()
        return str(value)
