"""Wire-protocol constants and auth shared by client and server.

Stdlib-only - the client must stay importable in environments without the
``mcp`` package (e.g. gis_utils' qgis_bridge connecting from a plain
conda env).
"""

import importlib.metadata
import os
import pathlib
import struct

# ---------------------------------------------------------------------------
# Protocol constants - single source of truth for defaults across all modules
# ---------------------------------------------------------------------------

DEFAULT_HOST = "localhost"
DEFAULT_PORT = 9876
TIMEOUT_DEFAULT = 30  # seconds - most tool commands
TIMEOUT_LONG = 60  # seconds - execute_processing, render_map, execute_code, batch
RECV_CHUNK_SIZE = 65536  # bytes per recv/recv_into call
MAX_MESSAGE_SIZE = 10 * 1024 * 1024  # 10 MB - plugin-side buffer/message limit
HEADER_STRUCT = struct.Struct(">I")  # 4-byte big-endian uint32 length prefix

BATCH_BLOCKED_COMMANDS = frozenset(
    {
        "batch",
        "execute_code",
        "remove_layer",
        "delete_features",
        "set_setting",
        "reload_plugin",
        "rollback_edits",
        "execute_connection_sql",
        "import_layer_to_connection",
        "delete_field",
        "remove_layout",
    }
)


# Commands of the read-only MCP tools: what restricted mode allows by default.
# Mirrors qgis_mcp_plugin/wire.py's frozenset of the same name; tests assert the
# two stay identical, and that both match the tools' readOnlyHint.
READ_ONLY_COMMANDS = frozenset(
    {
        "diagnose",
        "evaluate_expression",
        "find_layer",
        "get_3d_screenshot",
        "get_active_layer",
        "get_algorithm_help",
        "get_bookmarks",
        "get_canvas_extent",
        "get_canvas_scale",
        "get_canvas_screenshot",
        "get_edit_status",
        "get_field_statistics",
        "get_layer_crs",
        "get_layer_extent",
        "get_layer_features",
        "get_layer_labeling",
        "get_layer_tree",
        "get_layers",
        "get_layout_info",
        "get_map_themes",
        "get_message_log",
        "get_plugin_info",
        "get_processing_job",
        "get_processing_providers",
        "get_project_info",
        "get_project_variables",
        "get_qgis_info",
        "get_raster_info",
        "get_selection",
        "get_setting",
        "get_unique_values",
        "identify_features",
        "list_checkpoints",
        "list_connection_tables",
        "list_connections",
        "list_layouts",
        "list_plugins",
        "list_processing_algorithms",
        "list_processing_models",
        "ping",
        "sample_raster_values",
        "transform_coordinates",
        "validate_expression",
    }
)


# Values of QGIS_MCP_MODE that leave every command available.
FULL_MODES = frozenset({"", "full"})

# In QGIS_MCP_ALLOW: every command, so QGIS_MCP_DENY alone says what is refused.
ALL_COMMANDS = "*"


def _command_names(environ, name):
    raw = environ.get(name, "")
    return frozenset(part.strip() for part in raw.split(",") if part.strip())


def restricted_mode_on(environ=None):
    """Whether QGIS_MCP_MODE asks for restricted mode. ValueError for an unknown mode."""
    environ = os.environ if environ is None else environ
    mode = environ.get("QGIS_MCP_MODE", "").strip().lower()
    if mode in FULL_MODES:
        return False
    if mode != "restricted":
        raise ValueError(f"QGIS_MCP_MODE={mode!r} is not 'restricted' or 'full'")
    return True


def restricted_commands(environ=None, known=None):
    """The commands restricted mode lets through, or None when it is off.

    Same rules as ``restricted_commands`` in qgis_mcp_plugin/wire.py, which is
    what enforces them; a test runs both on the same environments.

    ``QGIS_MCP_MODE=restricted`` starts from READ_ONLY_COMMANDS; ``QGIS_MCP_ALLOW``
    adds and ``QGIS_MCP_DENY`` removes comma-separated command names, deny
    winning. ``QGIS_MCP_ALLOW=*`` adds every command in *known*, for a setup
    that only refuses what QGIS_MCP_DENY names. Unset, empty or ``full`` leaves restricted mode off. Any other mode
    raises ValueError rather than guessing which one was meant, and so does a
    name in either list that is not in *known* (when given), since a misspelt
    deny would otherwise leave the command allowed without a word.
    """
    environ = os.environ if environ is None else environ
    if not restricted_mode_on(environ):
        return None
    allow = _command_names(environ, "QGIS_MCP_ALLOW")
    deny = _command_names(environ, "QGIS_MCP_DENY")
    if ALL_COMMANDS in allow:
        if known is None:
            raise ValueError(f"QGIS_MCP_ALLOW={ALL_COMMANDS} needs the list of known commands")
        allow = (allow - {ALL_COMMANDS}) | frozenset(known)
    if known is not None:
        unknown = sorted((allow | deny) - frozenset(known))
        if unknown:
            raise ValueError(
                f"QGIS_MCP_ALLOW/QGIS_MCP_DENY name unknown commands: {', '.join(unknown)}"
            )
    return (READ_ONLY_COMMANDS | allow) - deny


class CommandTimeout(ConnectionError):
    """The command reached QGIS but the client gave up waiting for its response.

    A ``ConnectionError`` so every existing reconnect path still fires, but its
    own type because the two halves mean different things to a caller: failing
    to reach QGIS leaves nothing behind, while abandoning a response leaves the
    command running in QGIS. Retrying the second kind runs it twice.
    """


def get_auth_token():
    """Return the shared-secret socket token, or ``None`` when auth is disabled.

    Read from the ``QGIS_MCP_TOKEN`` environment variable. When unset or empty,
    authentication is off and behaviour is unchanged - the plugin accepts any
    command (the historical default). When set, the client attaches it to every
    command and the plugin rejects commands that don't present a matching token.
    """
    token = os.environ.get("QGIS_MCP_TOKEN", "").strip()
    return token or None


# Cap what goes on the wire and in front of a QGIS user: the plugin treats this
# as untrusted input, and no real version string is anywhere near this long.
MAX_VERSION_LENGTH = 32

_client_version = None


def get_client_version():
    """The qgis-mcp version this MCP server reports to the plugin.

    Read from the installed distribution metadata, which is what
    ``enrich_diagnose`` compares against the plugin's ``metadata.txt``. Running
    from a source checkout therefore reports the version recorded when the
    checkout was last installed, not what the working tree currently says - a
    stale record is a real mismatch, and the ``fix`` in the diagnose output says
    how to re-record it.

    Resolved once: it cannot change while the process lives, and this is on the
    path of every single command.
    """
    global _client_version
    if _client_version is None:
        try:
            _client_version = importlib.metadata.version("qgis-mcp")
        except importlib.metadata.PackageNotFoundError:
            _client_version = "unknown"
    return _client_version[:MAX_VERSION_LENGTH]


# How this MCP server was launched. Announced to the plugin so it can name the
# command that updates *this* install: `uv cache clean` and `uv sync` are not
# interchangeable, and only this side can tell the two apart.
INSTALL_UVX = "uvx"
INSTALL_SOURCE = "source"

# The checkout path travels with INSTALL_SOURCE and ends up in the QGIS log and
# the configurator, so it is capped like the version string.
MAX_PATH_LENGTH = 160

_install_info = None


def get_install_info():
    """``(kind, root)``: how this MCP server was installed, and from where.

    ``root`` is the checkout path for ``INSTALL_SOURCE`` and ``None`` for
    ``INSTALL_UVX``. A source checkout has a pyproject.toml two levels above
    this module; a uvx install lives in an ephemeral environment that does not.

    Only the *kind* crosses the socket, never a ready-made command string: the
    plugin shows the command to the user as something to run, so it builds it
    from its own literals rather than trusting text from a peer.

    Lives here rather than in ``helpers`` because the client sends this on every
    command and must stay importable without ``mcp``. Resolved once: it cannot
    change while the process lives.
    """
    global _install_info
    if _install_info is None:
        repo_root = pathlib.Path(__file__).resolve().parents[2]
        if (repo_root / "pyproject.toml").is_file():
            _install_info = (INSTALL_SOURCE, str(repo_root)[:MAX_PATH_LENGTH])
        else:
            _install_info = (INSTALL_UVX, None)
    return _install_info


def get_update_command():
    """The command that updates *this* MCP server install, for local reporting.

    Used by ``enrich_diagnose``, which runs on this side of the socket, so the
    string is safe to build here. The plugin has its own copy of these templates
    for the same reason in reverse.
    """
    kind, root = get_install_info()
    if kind == INSTALL_SOURCE:
        # Deliberately no `git pull`: the mismatch is a stale *recorded* version
        # in the venv, not out-of-date source, and touching someone's working
        # tree is not this tool's business. `uv sync` re-records it.
        return f'uv --directory "{root}" sync'
    # uvx caches the built package per source URL, and the configured URL points
    # at a branch archive, so nothing re-downloads until the cache is dropped.
    return "uv cache clean qgis-mcp"
