"""Handlers for QGIS itself: health, versions, message log, plugins, settings."""

import ast
import contextlib
import io
import math
import os
import sys
import time
import traceback

try:
    from datetime import UTC, datetime
except ImportError:
    from datetime import datetime, timezone

    UTC = timezone.utc  # noqa: UP017  (fallback path: datetime.UTC unavailable pre-3.11)

from typing import ClassVar

from qgis.core import (
    Qgis,
    QgsApplication,
    QgsCoordinateReferenceSystem,
    QgsMessageLog,
    QgsProject,
    QgsRasterLayer,
    QgsSettings,
    QgsVectorLayer,
)
from qgis.utils import (
    active_plugins,
    available_plugins,
    plugin_paths,
    pluginMetadata,
    reloadPlugin,
)

from ..compat import MSG_INFO
from ..constants import PLUGIN_PACKAGE, plugin_version
from ..errors import CommandError
from ..registry import command
from ..wire import audit_log_path, code_running_setting, secret_setting_key


class _CodeDeadline(BaseException):
    """Raised by the execute_code trace function once the budget is spent.

    A BaseException so a script's ``except Exception`` cannot swallow it: Python
    unsets a trace function that raised, so a caught deadline never fires again.
    """


_RERAISE = "__qgis_mcp_reraise_deadline__"


def _reraise_deadline(exc):
    """Called first in every script handler that could catch the deadline."""
    if isinstance(exc, _CodeDeadline):
        raise exc


def _names_base_exception(node):
    """``BaseException`` or ``<anything>.BaseException`` (``builtins.BaseException``)."""
    if isinstance(node, ast.Attribute):
        return node.attr == "BaseException"
    return isinstance(node, ast.Name) and node.id == "BaseException"


class _ReraiseDeadline(ast.NodeTransformer):
    """Make a script's bare ``except:`` / ``except BaseException`` re-raise the deadline.

    Python unsets a trace function that raised, so a deadline the script catches
    never fires again and a loop after it would freeze QGIS.
    """

    @staticmethod
    def _catches_base(node):
        if node is None:
            return True
        names = node.elts if isinstance(node, ast.Tuple) else [node]
        # `builtins.BaseException` too. An alias bound at run time (B =
        # BaseException) cannot be seen here; the result's timed_out still
        # reports a script that swallowed the deadline.
        return any(_names_base_exception(n) for n in names)

    def visit_ExceptHandler(self, node):
        self.generic_visit(node)
        if not self._catches_base(node.type):
            return node
        if node.type is None:
            node.type = ast.copy_location(ast.Name(id="BaseException", ctx=ast.Load()), node)
        if node.name is None:
            node.name = "__qgis_mcp_exc__"
        call = ast.Expr(
            ast.Call(
                func=ast.Name(id=_RERAISE, ctx=ast.Load()),
                args=[ast.Name(id=node.name, ctx=ast.Load())],
                keywords=[],
            )
        )
        node.body.insert(0, ast.copy_location(call, node))
        return node


def _plugin_meta(name, key):
    # QGIS answers a key metadata.txt lacks with the string "__error__".
    value = pluginMetadata(name, key)
    return "" if value in (None, "__error__") else value


def _plugin_folder(name):
    # "path" is no metadata.txt key: look for the folder where QGIS loads plugins.
    folders = (os.path.join(root, name) for root in plugin_paths)
    return next((f for f in folders if os.path.isdir(f)), "")


class SystemHandlers:
    """QGIS health, versions, message log, plugin list and settings."""

    # Below the client's TIMEOUT_LONG (60s) for the same reason as
    # ProcessingHandlers._PROCESSING_TIMEOUT: the plugin gives up, and says why,
    # before the client abandons the request and the result is lost (#43).
    _CODE_TIMEOUT = 55
    _CODE_FILENAME = "<qgis_mcp execute_code>"

    def _deadline_tracer(self, deadline):
        """Trace function that raises _CodeDeadline once *deadline* has passed.

        Checked on every function call anywhere and on every line of the script's
        own frames (module level and the functions it defines), never on lines
        inside library code, so the cost is proportional to the script rather
        than to what it calls. A single blocking call (time.sleep, a GDAL warp)
        cannot be interrupted this way: it returns when it returns, and the
        check fires right after.
        """

        def trace(frame, event, arg):
            # Only before work starts (a call, a line), never on return: a script
            # that finishes late has finished, and saying it was cancelled would
            # send the caller looking for work that was actually done.
            if event in ("call", "line") and time.monotonic() >= deadline:
                trace.fired = True
                raise _CodeDeadline
            return trace if frame.f_code.co_filename == self._CODE_FILENAME else None

        trace.fired = False
        return trace

    @command
    def ping(self, **kwargs):
        return {"pong": True}

    @command
    def diagnose(self, **kwargs):
        """Run diagnostic checks and return health status."""
        checks = []
        overall = "healthy"

        def check(name, detail_of, fail_status="error", fail_overall="degraded"):
            """Append one check, degrading the overall status when it raises."""
            nonlocal overall
            try:
                checks.append({"name": name, "status": "ok", "detail": detail_of()})
            except Exception as e:
                checks.append({"name": name, "status": fail_status, "detail": str(e)})
                if overall != "error":
                    overall = fail_overall

        def qgis_info():
            from qgis.PyQt.QtCore import QT_VERSION_STR as qt_ver

            return {
                "qgis_version": Qgis.version(),
                "python_version": sys.version.split()[0],
                "qt_version": qt_ver,
            }

        def active_providers():
            registry = QgsApplication.processingRegistry()
            return [p.id() for p in registry.providers() if p.isActive()]

        def project_info():
            project = QgsProject.instance()
            return {
                "loaded": bool(project.fileName()),
                "path": project.fileName() or None,
                "layer_count": len(project.mapLayers()),
            }

        # 1. QGIS info. Its failure is fatal; every other check only degrades.
        check("qgis", qgis_info, fail_overall="error")

        # 2. Plugin version
        check("plugin_version", plugin_version)

        # 3. Connected clients
        client_count = len(self.clients)
        checks.append({"name": "connected_clients", "status": "ok", "detail": client_count})

        if self._allowed is not None:
            checks.append(
                {
                    "name": "restricted_mode",
                    "status": "ok",
                    "detail": {"mode": "restricted", "allowed": sorted(self._allowed)},
                }
            )

        max_rows, max_side = self._read_caps
        if max_rows is not None or max_side is not None:
            checks.append(
                {
                    "name": "read_caps",
                    "status": "ok",
                    "detail": {"max_rows": max_rows, "max_image_side": max_side},
                }
            )

        audit_path = audit_log_path(os.environ)
        if audit_path is not None:
            checks.append({"name": "audit_log", "status": "ok", "detail": audit_path})

        # 3b. Which MCP server versions have talked to this plugin. The client
        # adds its own comparison (version_match), but reporting it from the
        # plugin's side covers several clients on one QGIS, where only some are
        # out of date - and it is empty against a server older than 0.10.
        seen = sorted(self.client_versions)
        drifted = [v for v in seen if v != plugin_version()]
        detail = {"seen": seen, "plugin": plugin_version(), "drifted": drifted}
        # The update command each drifted client announced for itself. Absent
        # against a client too old to send one.
        fixes = {v: self.client_fixes[v] for v in drifted if v in self.client_fixes}
        if fixes:
            detail["fixes"] = fixes
        checks.append(
            {
                "name": "client_versions",
                "status": "mismatch" if drifted else "ok",
                "detail": detail,
            }
        )

        # 4. Processing providers
        check("processing_providers", active_providers, fail_status="degraded")

        # 5. Project status
        check("project", project_info)

        return {"status": overall, "checks": checks}

    @command
    def get_qgis_info(self, **kwargs):
        info = {
            "qgis_version": Qgis.version(),
            "profile_folder": QgsApplication.qgisSettingsDirPath(),
            "plugins_count": len(active_plugins),
            # Identity, so a client driving several QGIS windows can tell which one
            # answered rather than inferring it from the port. The pid is unique and
            # stable; the window title is what the user reads in the taskbar and
            # already carries the project name.
            "pid": os.getpid(),
        }
        if self.iface is not None:
            with contextlib.suppress(Exception):
                info["window_title"] = self.iface.mainWindow().windowTitle()
        return info

    @staticmethod
    def _code_budget(timeout):
        """*timeout* as seconds above 0; nan and inf would switch the deadline off."""
        try:
            budget = float(timeout)
        except (TypeError, ValueError):
            budget = math.nan
        if isinstance(timeout, bool) or not math.isfinite(budget) or budget <= 0:
            raise CommandError(f"timeout must be a number of seconds above 0, got {timeout!r}")
        return budget

    @command
    def execute_code(self, code, timeout=None, **kwargs):
        QgsMessageLog.logMessage(f"Executing code ({len(code)} chars)", self.LOG_TAG, MSG_INFO)
        budget = self._CODE_TIMEOUT if timeout is None else self._code_budget(timeout)
        started = time.monotonic()
        stdout_capture = io.StringIO()
        stderr_capture = io.StringIO()
        original_stdout = sys.stdout
        original_stderr = sys.stderr
        previous_trace = sys.gettrace()

        def output(**fields):
            fields["stdout"] = stdout_capture.getvalue()
            fields["stderr"] = stderr_capture.getvalue()
            fields["elapsed"] = round(time.monotonic() - started, 2)
            return fields

        try:
            sys.stdout = stdout_capture
            sys.stderr = stderr_capture

            namespace = {
                "qgis": Qgis,
                "QgsProject": QgsProject,
                "iface": self.iface,
                "QgsApplication": QgsApplication,
                "QgsVectorLayer": QgsVectorLayer,
                "QgsRasterLayer": QgsRasterLayer,
                "QgsCoordinateReferenceSystem": QgsCoordinateReferenceSystem,
                _RERAISE: _reraise_deadline,
            }

            tree = _ReraiseDeadline().visit(ast.parse(code, self._CODE_FILENAME))
            compiled = compile(ast.fix_missing_locations(tree), self._CODE_FILENAME, "exec")
            tracer = self._deadline_tracer(started + budget)
            sys.settrace(tracer)
            try:
                exec(compiled, namespace)  # nosec B102 - intentional: MCP execute_code tool
            finally:
                sys.settrace(previous_trace)
            if tracer.fired:
                # Swallowed anyway (contextlib.suppress(BaseException), a return
                # in finally): it finished, but past the deadline, untimed.
                raise _CodeDeadline
            return output(executed=True)
        except _CodeDeadline:
            return output(
                executed=False,
                timed_out=True,
                error=(
                    f"Code cancelled after {budget:g}s (timeout). Pass a larger 'timeout' or "
                    "split the work into smaller scripts; side effects up to this point stand."
                ),
            )
        except SystemExit as e:
            # exit()/quit()/sys.exit() must not leave here: escaping the QTimer
            # slot that dispatches commands terminates QGIS itself.
            return output(
                executed=False,
                error=f"Code called exit ({e.code!r}); QGIS was not closed.",
                traceback=traceback.format_exc(),
            )
        except Exception as e:
            return output(executed=False, error=str(e), traceback=traceback.format_exc())
        finally:
            sys.stdout = original_stdout
            sys.stderr = original_stderr

    _LEVEL_MAP: ClassVar[dict[int, str]] = {
        0: "info",
        1: "warning",
        2: "critical",
        3: "success",
        4: "none",
    }

    def _capture_message(self, message, tag, level, *_extra):
        """Capture a message log entry into the deque.

        QGIS 4.x messageReceivedWithFormat sends a 4th arg (StringFormat);
        *_extra absorbs it so the same handler works for both signals.
        """
        self._message_log.append(
            {
                "tag": tag,
                "message": message,
                "level": self._LEVEL_MAP.get(int(level), str(level)),
                "timestamp": datetime.now(tz=UTC).isoformat(),
            }
        )

    @command
    def get_message_log(self, level=None, tag=None, limit=100, **kwargs):
        if limit < 0:
            raise CommandError(f"limit must be 0 or more, got {limit}")
        entries = list(self._message_log)
        entries.reverse()  # newest first
        if level:
            # An unknown level ("error") used to filter everything out silently.
            level = level.lower()
            if level not in self._LEVEL_MAP.values():
                raise CommandError(
                    f"Unknown level: {level!r}. Use one of {sorted(self._LEVEL_MAP.values())}"
                )
            entries = [e for e in entries if e["level"] == level]
        if tag:
            entries = [e for e in entries if e["tag"] == tag]
        total = len(entries)
        # The log holds QGIS's and every plugin's messages, not only ours: a
        # provider's failed-connection message carries the URI, password and all.
        entries = [{**e, "message": self._redact_uri(e["message"])} for e in entries[:limit]]
        return {
            "messages": entries,
            "count": len(entries),
            "total": total,
            "truncated": total > len(entries),
        }

    @command
    def list_plugins(self, enabled_only=False, **kwargs):
        names = active_plugins if enabled_only else available_plugins
        result = [
            {
                "name": name,
                "enabled": name in active_plugins,
                "version": _plugin_meta(name, "version"),
                "path": _plugin_folder(name),
            }
            for name in sorted(names)
        ]
        return {"plugins": result, "count": len(result)}

    @command
    def get_plugin_info(self, plugin_name, **kwargs):
        if plugin_name not in available_plugins and plugin_name not in active_plugins:
            raise CommandError(f"Plugin not found: {plugin_name}")

        return {
            "name": plugin_name,
            "enabled": plugin_name in active_plugins,
            "version": _plugin_meta(plugin_name, "version"),
            "description": _plugin_meta(plugin_name, "description"),
            "author": _plugin_meta(plugin_name, "author"),
            "path": _plugin_folder(plugin_name),
        }

    @command
    def reload_plugin(self, plugin_name, **kwargs):
        if plugin_name == PLUGIN_PACKAGE:
            raise CommandError("Cannot reload MCP plugin (would break the connection)")
        if plugin_name not in active_plugins:
            raise CommandError(f"Plugin not active: {plugin_name}")
        started = reloadPlugin(plugin_name)
        # A plugin whose code no longer loads is dropped from active_plugins
        # (QGIS 4 also returns False); its error only reaches the message bar.
        if started is False or plugin_name not in active_plugins:
            raise CommandError(
                f"Plugin {plugin_name} failed to start after reload; see the QGIS message log"
            )
        return {"reloaded": plugin_name, "ok": True}

    @command
    def get_setting(self, key, **kwargs):
        # get_setting is read-only, so restricted mode allows it: it must not
        # hand out the plain-text passwords QGIS keeps in its settings.
        if secret_setting_key(key):
            raise CommandError(f"Refusing to read credential setting: {key}")
        settings = QgsSettings()
        value = settings.value(key)
        return {
            "key": key,
            "value": value,
            "exists": settings.contains(key),
        }

    @command
    def set_setting(self, key, value, **kwargs):
        # With execute_code refused (restricted mode, QGIS_MCP_DENY), turning
        # macros on and then loading a project would run that project's Python
        # anyway: the deny would be undone by two allowed commands.
        allowed = getattr(self, "_allowed", None)
        if allowed is not None and "execute_code" not in allowed and code_running_setting(key):
            raise CommandError(
                f"Refusing to set {key}: it lets projects run Python, and execute_code is "
                "not allowed here"
            )
        settings = QgsSettings()
        settings.setValue(key, value)
        return {"ok": True, "key": key}
