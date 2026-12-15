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


# Mirrors qgis_mcp_plugin.wire (a test pins the copies together): the MCP server
# hides the tools restricted mode refuses, the plugin refuses the commands.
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
        "get_label_diagnostics",
        "get_layer_crs",
        "get_layer_extent",
        "get_layer_features",
        "get_layer_info",
        "get_layer_labeling",
        "get_layer_schema",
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


# Restricted mode (QGIS_MCP_MODE=restricted): only the read-only commands plus
# `batch` (each entry in a batch is checked on its own) are allowed, adjusted by
# the comma-separated QGIS_MCP_ALLOW / QGIS_MCP_DENY lists. Mirrored in
# qgis_mcp.protocol, which the MCP server uses to hide the refused tools; a test
# pins the two copies together.
# In QGIS_MCP_ALLOW: every known command, so QGIS_MCP_DENY alone says what is
# refused (e.g. everything but execute_code and the SQL tools).
ALL_COMMANDS = "*"


def allowed_commands(environ, known=None):
    """The commands this installation allows, None when no restriction is set.

    Raises ValueError for a mode other than ``restricted``, for ALLOW/DENY
    without that mode (they would be silently ignored, a false protection) and,
    when *known* is given, for a name that is not a command (a typo in DENY
    must not leave the command open). ``QGIS_MCP_ALLOW=*`` stands for every
    command in *known*, and raises ValueError without it.
    """
    mode = environ.get("QGIS_MCP_MODE", "").strip().lower()
    lists = {
        key: {n.strip() for n in environ.get(key, "").split(",") if n.strip()}
        for key in ("QGIS_MCP_ALLOW", "QGIS_MCP_DENY")
    }
    if mode not in ("", "restricted"):
        raise ValueError(f"QGIS_MCP_MODE={mode!r} is not supported; use 'restricted' or unset it")
    if not mode:
        if lists["QGIS_MCP_ALLOW"] or lists["QGIS_MCP_DENY"]:
            raise ValueError("QGIS_MCP_ALLOW / QGIS_MCP_DENY need QGIS_MCP_MODE=restricted")
        return None
    if ALL_COMMANDS in lists["QGIS_MCP_ALLOW"]:
        if known is None:
            raise ValueError(f"QGIS_MCP_ALLOW={ALL_COMMANDS} needs the list of known commands")
        lists["QGIS_MCP_ALLOW"] = (lists["QGIS_MCP_ALLOW"] - {ALL_COMMANDS}) | set(known)
    if known is not None:
        unknown = sorted((lists["QGIS_MCP_ALLOW"] | lists["QGIS_MCP_DENY"]) - set(known))
        if unknown:
            raise ValueError(f"Unknown command(s) in QGIS_MCP_ALLOW / QGIS_MCP_DENY: {unknown}")
    return frozenset(
        (READ_ONLY_COMMANDS | {"batch"} | lists["QGIS_MCP_ALLOW"]) - lists["QGIS_MCP_DENY"]
    )


def token_required(environ):
    """Whether a token is mandatory even on loopback: QGIS_MCP_REQUIRE_TOKEN, or restricted mode.

    Mirrored in qgis_mcp_plugin.wire / qgis_mcp.protocol; a test pins the copies.
    """
    flag = environ.get("QGIS_MCP_REQUIRE_TOKEN", "").strip().lower() in ("1", "true", "yes", "on")
    return flag or environ.get("QGIS_MCP_MODE", "").strip().lower() == "restricted"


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
