"""Stdlib-only wire helpers for the plugin's socket server.

Deliberately free of ``qgis`` imports so the framing logic can be unit-tested
outside QGIS - the plugin-side mirror of ``qgis_mcp.protocol`` on the client
side. Must stay importable on Python 3.9 (QGIS 3.28 ships it).
"""

from __future__ import annotations

import errno
import json
import os
import re
import struct
import time

HEADER_STRUCT = struct.Struct(">I")  # 4-byte big-endian uint32 length prefix
RECV_CHUNK_SIZE = 65536
MAX_MESSAGE_SIZE = 10 * 1024 * 1024  # 10 MB - inbound frame/buffer limit

# Cap on bytes queued for one client that has stopped reading. Renders and
# screenshots are base64 and can legitimately reach several MB, so this sits
# well above a single large response but still bounds a stalled peer.
# Per client: MAX_CLIENTS (10) stalled peers would hold 640 MB in the worst
# case, which is why the connection count is capped too.
MAX_OUTBOUND_BYTES = 64 * 1024 * 1024  # 64 MB

# Commands refused inside a `batch`. Mirrors qgis_mcp.protocol's frozenset of
# the same name; tests assert the two stay identical. Enforced here (plugin
# side) as well as in the MCP server so a direct socket client cannot slip a
# destructive command past the confirmation flow by wrapping it in a batch.
# `batch` itself is listed: nesting is refused, so no depth to bound.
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

# The read-only commands (a test pins them to the MCP tools' readOnlyHint). They
# are left out of the session journal that export_session replays, and they are
# what restricted mode allows. UNRECORDED_COMMANDS adds the
# bookkeeping that makes no sense in a replay. `batch` is out because each
# command in it is journaled on its own; start_processing_job is journaled
# when the job finishes, as the execute_processing call a replay can wait on.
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

UNRECORDED_COMMANDS = READ_ONLY_COMMANDS | frozenset(
    {
        "batch",
        "cancel_processing_job",
        "create_checkpoint",
        "export_session",
        "restore_checkpoint",
        "start_processing_job",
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


# Read caps (QGIS_MCP_MAX_ROWS, QGIS_MCP_MAX_IMAGE_SIDE): off unless set. They
# bound what one call can hand the client, whatever the client asks for.
# Commands whose `limit` says how many rows of data come back.
ROW_LIMITED_COMMANDS = frozenset(
    {
        "execute_connection_sql",
        "execute_sql",
        "get_layer_features",
        "get_unique_values",
        "identify_features",
    }
)
# Commands whose `width` and `height` size the image that comes back.
IMAGE_SIZED_COMMANDS = frozenset({"render_map_base64"})
# Always on, whatever QGIS_MCP_MAX_IMAGE_SIDE says: the largest side, in pixels,
# of any image the plugin renders. QGIS allocates the whole image up front
# (4 bytes a pixel), so 100000 x 100000 asks for 40 GB and takes QGIS down.
# 8192 x 8192 is 256 MB - and a PNG past the 64 MB response cap is refused anyway.
HARD_MAX_IMAGE_SIDE = 8192


def image_side_limit(caps):
    """The largest image side a render may produce: the hard ceiling, or a lower read cap."""
    max_side = caps[1]
    return HARD_MAX_IMAGE_SIDE if max_side is None else min(max_side, HARD_MAX_IMAGE_SIDE)


def image_size_refusal(what, width, height, limit, hint=""):
    """Why a *width* x *height* image is too large to render, else None."""
    if width <= limit and height <= limit:
        return None
    setting = "the plugin's ceiling" if limit == HARD_MAX_IMAGE_SIDE else "QGIS_MCP_MAX_IMAGE_SIDE"
    return (
        f"{what} would be {int(width)} x {int(height)} px; the largest side allowed is "
        f"{limit} px ({setting}).{f' {hint}' if hint else ''}"
    )


def _cap(environ, name):
    raw = environ.get(name, "").strip()
    if not raw:
        return None
    try:
        value = int(raw)
    except ValueError:
        value = 0
    if value < 1:
        raise ValueError(f"{name}={raw!r} is not a whole number above 0")
    return value


def read_caps(environ):
    """(most rows, largest image side) a call may return; None where no cap is set.

    Raises ValueError for a value that is not a whole number above 0, so a typo
    is a refusal to start rather than a cap silently not applied.
    """
    return _cap(environ, "QGIS_MCP_MAX_ROWS"), _cap(environ, "QGIS_MCP_MAX_IMAGE_SIDE")


def shown(value, limit=64):
    """*value* as text for an error or log line, cut to *limit* characters.

    For values a peer chose: an unknown command type of 10 MB was echoed back
    whole and written to the QGIS log.
    """
    text = value if isinstance(value, str) else repr(value)
    return text if len(text) <= limit else f"{text[:limit]}... ({len(text)} chars)"


def _within(value, low, high):
    return isinstance(value, int) and not isinstance(value, bool) and low <= value <= high


def read_cap_refusal(cmd_type, params, defaults, caps):
    """Why this call would return more than the caps allow, else None.

    A value the caller passed above a cap is refused, not trimmed: a caller who
    asked for 500 rows and silently got 100 would take them for all of them.
    A negative limit is refused too, since -1 means "no limit" to QGIS. A
    parameter the caller left out whose default is above the cap is set to the
    cap in *params* (get_unique_values defaults to 1000 rows, render_map to
    800 px wide), so a call that asks for nothing in particular still runs.
    *defaults* maps the handler's parameter names to their default values.
    """
    max_rows, max_side = caps
    checks = []
    if max_rows is not None and cmd_type in ROW_LIMITED_COMMANDS:
        checks.append(("limit", 0, max_rows, "QGIS_MCP_MAX_ROWS"))
    if max_side is not None and cmd_type in IMAGE_SIZED_COMMANDS:
        checks += [(name, 1, max_side, "QGIS_MCP_MAX_IMAGE_SIDE") for name in ("width", "height")]
    for name, low, high, setting in checks:
        if name in params:
            if not _within(params[name], low, high):
                return (
                    f"{cmd_type}: {name} must be a whole number from {low} to {high} "
                    f"({setting} caps it); got {shown(repr(params[name]))}"
                )
        elif not _within(defaults.get(name), low, high):
            params[name] = high


# Audit log (QGIS_MCP_AUDIT_LOG): one JSON line per command, written by the
# plugin. Time, command name, outcome and duration only - never parameters or
# results - so the file holds no project data and can be kept.
AUDIT_MAX_BYTES = 5 * 1024 * 1024
# Older files kept, <path>.1 (newest) to <path>.5: with only .1, about 10 MB of
# auth_failed lines from a token-less peer was enough to push all history out.
AUDIT_BACKUPS = 5
_MAX_AUDIT_NAME = 64


def audit_log_path(environ):
    """Where to append audit lines, or None when QGIS_MCP_AUDIT_LOG is unset."""
    raw = environ.get("QGIS_MCP_AUDIT_LOG", "").strip()
    return os.path.expanduser(raw) if raw else None


def audit_line(command, outcome, seconds, when=None, known=None, suppressed=0):
    """One audit record as a JSON line (no trailing newline).

    *command* comes off the socket, so anything that is not a short string is
    recorded as ``<invalid>``, and with *known* given, a string that is not one
    of those names as ``<unknown>``: a client could otherwise put any text in
    the file, before authentication too. JSON encoding keeps a name on one line.
    """
    if not isinstance(command, str) or len(command) > _MAX_AUDIT_NAME:
        command = "<invalid>"
    elif known is not None and command not in known:
        command = "<unknown>"
    record = {
        "ts": time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(when)),
        "command": command,
        "outcome": outcome,
        "ms": max(0, int(seconds * 1000)),
    }
    if suppressed:
        # Lines of this outcome not written since the last one (rate limit).
        record["suppressed"] = int(suppressed)
    return json.dumps(record)


def append_audit(path, line, max_bytes=AUDIT_MAX_BYTES, backups=AUDIT_BACKUPS):
    """Append *line*, rotating a file past *max_bytes* to ``<path>.1`` first.

    Rotation shifts ``.1`` .. ``.<backups - 1>`` up by one, dropping the oldest.

    Returns the OSError instead of raising it: a full disk or a read-only
    folder must never fail the command being audited.
    """
    try:
        folder = os.path.dirname(path)
        if folder:
            os.makedirs(folder, exist_ok=True)
        if os.path.exists(path) and os.path.getsize(path) > max_bytes:
            for n in range(backups - 1, 0, -1):
                if os.path.exists(f"{path}.{n}"):
                    os.replace(f"{path}.{n}", f"{path}.{n + 1}")
            os.replace(path, path + ".1")
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except OSError as exc:
        return exc
    return None


def token_required(environ):
    """Whether a token is mandatory even on loopback: QGIS_MCP_REQUIRE_TOKEN, or restricted mode.

    Mirrored in qgis_mcp_plugin.wire / qgis_mcp.protocol; a test pins the copies.
    """
    flag = environ.get("QGIS_MCP_REQUIRE_TOKEN", "").strip().lower() in ("1", "true", "yes", "on")
    return flag or environ.get("QGIS_MCP_MODE", "").strip().lower() == "restricted"


_SECRET_KEY_EXACT = frozenset({"pass", "pwd", "pw"})
_SECRET_KEY_PARTS = ("password", "passwd", "passphrase", "secret", "token", "apikey", "privatekey")


def secret_setting_key(key):
    """Whether a QgsSettings *key* names a credential that ``get_setting`` must not return.

    QGIS stores saved connection passwords in plain text under keys such as
    ``PostgreSQL/connections/<name>/password``. Matched on the key's last
    segment, case-insensitively (Windows registry keys are), split on ``/``
    and ``\\`` with empty segments dropped as QSettings normalizes them, and
    with ``_``/``-``/``.`` ignored so ``api_key`` and ``api-key`` match too.
    """
    segments = [s for s in str(key).replace("\\", "/").split("/") if s]
    if not segments:
        return False
    last = "".join(c for c in segments[-1].lower() if c not in "_-. ")
    return last in _SECRET_KEY_EXACT or any(part in last for part in _SECRET_KEY_PARTS)


# QgsSettings keys that let a loaded project run its own Python: macros, and
# their newer "embedded Python" spelling. Matched on the last segment.
_CODE_RUNNING_SETTINGS = frozenset({"enablemacros", "enablepythonembedded"})


def code_running_setting(key):
    """Whether writing *key* would let projects run embedded Python on load."""
    segments = [s for s in str(key).replace("\\", "/").split("/") if s]
    return bool(segments) and segments[-1].lower() in _CODE_RUNNING_SETTINGS


# Errnos meaning "socket buffer full, try again later" rather than a real error.
_WOULD_BLOCK = frozenset({errno.EAGAIN, errno.EWOULDBLOCK})


# SQLite's own tokens that can hold a ";" or a quote without ending anything.
_SQL_COMMENT = r"--[^\n]*|/\*.*?(?:\*/|\Z)"
_SQL_QUOTED = r"'[^']*(?:''[^']*)*'|\"[^\"]*(?:\"\"[^\"]*)*\"|`[^`]*(?:``[^`]*)*`|\[[^\]]*\]"
_SQL_TOKEN = re.compile(f"(?P<comment>{_SQL_COMMENT})|(?P<quoted>{_SQL_QUOTED})|.", re.DOTALL)


def sql_refusal(query, unsafe_names=False):
    """Why *query* cannot be a virtual layer's query, None when it can.

    QGIS pastes it into a script SQLite runs statement by statement, so whatever
    follows a ";" would run as well. With *unsafe_names* (some layer has a double
    quote in its name), a query quoting one is refused too: QGIS looks an
    undeclared table up by name and pastes that name in unescaped.
    """
    ended = False
    for token in _SQL_TOKEN.finditer(query):
        text = token.group()
        if token.lastgroup == "comment" or text.isspace():
            continue
        if text == ";":
            ended = True
        elif ended:
            return "The query must be a single SELECT statement"
        elif unsafe_names and token.lastgroup == "quoted" and '"' in text[1:-1]:
            return "The query quotes a name with a double quote in it: rename that layer first"
    return None


class OutboundOverflow(Exception):
    """Raised when a client's unsent backlog exceeds ``MAX_OUTBOUND_BYTES``."""


def frame(payload: bytes) -> bytes:
    """Return *payload* prefixed with its 4-byte big-endian length header."""
    return HEADER_STRUCT.pack(len(payload)) + payload


def zip_strict(*iterables):
    """``zip(*iterables, strict=True)`` that also works on Python 3.9.

    The ``strict`` keyword landed in 3.10, and QGIS bundles 3.9 well past the
    plugin's 3.28 minimum. Calling it there raises "zip() takes no keyword
    arguments" at call time - an error CI never sees, because the test suite
    runs on a newer interpreter.

    Inputs are materialised so length can be compared up front; every call
    site here passes short, already-realised sequences.
    """
    columns = [list(it) for it in iterables]
    if len({len(c) for c in columns}) > 1:
        raise ValueError(
            "zip_strict() argument lengths differ: " + ", ".join(str(len(c)) for c in columns)
        )
    return zip(*columns)


class OutboundBuffer:
    """Bytes queued for one non-blocking client socket.

    ``socket.sendall`` cannot be used on a non-blocking socket: when the kernel
    send buffer fills mid-payload it raises ``BlockingIOError`` having already
    written an unknown prefix, leaving a half-written frame on the wire and a
    permanently desynced peer. This queues the remainder instead and drains it
    on later event-loop ticks.
    """

    def __init__(self, max_bytes: int = MAX_OUTBOUND_BYTES) -> None:
        self._buf = bytearray()
        # How much of _buf has already been written. Dropping the written
        # prefix after every partial send would copy the whole remainder each
        # time, which is quadratic on exactly the payloads that need several
        # sends (multi-MB renders through a small kernel buffer).
        self._start = 0
        self._max_bytes = max_bytes

    def __len__(self) -> int:
        return len(self._buf) - self._start

    @property
    def pending(self) -> bool:
        """True when bytes are still waiting to be written."""
        return len(self._buf) > self._start

    def append(self, data: bytes) -> None:
        """Queue *data*, raising :class:`OutboundOverflow` past the cap."""
        if len(self) + len(data) > self._max_bytes:
            raise OutboundOverflow(
                f"outbound backlog would exceed {self._max_bytes} bytes "
                f"({len(self)} queued, {len(data)} more) - client is not reading"
            )
        self._buf.extend(data)

    def flush(self, sock) -> bool:
        """Write as much as the socket accepts. True when fully drained.

        Partial writes and would-block conditions leave the remainder queued
        for the next call. Real socket errors propagate.
        """
        while self._start < len(self._buf):
            start = self._start
            try:
                sent = sock.send(memoryview(self._buf)[start:])
            except BlockingIOError:
                sent = 0
            except OSError as exc:
                if exc.errno not in _WOULD_BLOCK:
                    raise
                sent = 0
            if sent <= 0:
                # No progress is possible right now (would-block, or a
                # non-blocking send returning 0): stop rather than spin.
                # Reclaim the written prefix once it is half the buffer, so a
                # peer that reads slowly does not hold the sent bytes as well.
                if self._start > len(self._buf) // 2:
                    del self._buf[: self._start]
                    self._start = 0
                return False
            self._start += sent
        del self._buf[:]  # fully drained
        self._start = 0
        return True
