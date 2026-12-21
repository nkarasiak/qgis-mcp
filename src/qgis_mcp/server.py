#!/usr/bin/env python3
"""
QGIS MCP Server - Exposes QGIS operations as MCP tools, resources, and prompts.
"""

import asyncio
import contextlib
import json
import logging
import os
import re
import secrets
import socket
import sys
import threading
import time
from collections import OrderedDict
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from logging.handlers import RotatingFileHandler
from typing import Any, Literal

try:
    from mcp.server.fastmcp import Context, FastMCP
    from mcp.server.fastmcp.prompts.base import UserMessage
except ModuleNotFoundError:  # mcp >= 2.0 renamed fastmcp -> mcpserver
    from mcp.server.mcpserver import Context
    from mcp.server.mcpserver import MCPServer as FastMCP
    from mcp.server.mcpserver.prompts.base import UserMessage
try:
    from mcp.shared.exceptions import McpError
except ImportError:  # mcp >= 2.0 renamed McpError -> MCPError
    from mcp.shared.exceptions import MCPError as McpError
try:
    from mcp.shared.exceptions import NoBackChannelError
except ImportError:  # mcp < 2.0 has no back-channel concept (initialize() is always duplex)
    NoBackChannelError = ()  # `except ():` catches nothing
try:
    from mcp.server.fastmcp.exceptions import ToolError
except ImportError:  # mcp >= 2.0; only ToolError text reaches the client on mcp >= 2.1
    from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import (
    Annotations,
    Completion,
    CompletionArgument,
    ImageContent,
    ToolAnnotations,
)
from pydantic import BaseModel, Field

from qgis_mcp.client import QgisMCPClient, ResponseLost, ResponseRejected
from qgis_mcp.helpers import (
    BATCH_BLOCKED_COMMANDS,
    DEFAULT_HOST,
    DEFAULT_PORT,
    TIMEOUT_DEFAULT,
    TIMEOUT_LONG,
    CommandTimeout,
    batch_entry_error,
    batch_timeout,
    code_failure_message,
    enrich_diagnose,
    feature_limit_error,
    make_layer_response,
    make_project_response,
    make_render_response,
    with_optional,
)
from qgis_mcp.protocol import allowed_commands, token_required


def _setup_logging() -> logging.Logger:
    """Configure structured logging with stderr + optional rotating file handler."""
    _logger = logging.getLogger("QgisMCPServer")
    _logger.handlers.clear()

    fmt = logging.Formatter("%(asctime)s - %(name)s - %(levelname)s - %(message)s")

    # stderr handler at WARNING+ to keep MCP stdio transport clean
    stderr_handler = logging.StreamHandler(sys.stderr)
    stderr_handler.setLevel(logging.WARNING)
    stderr_handler.setFormatter(fmt)
    _logger.addHandler(stderr_handler)

    # File handler (configurable via env vars)
    _default_log_file = os.path.join("~", ".local", "share", "qgis-mcp", "server.log")
    log_file_raw = os.environ.get("QGIS_MCP_LOG_FILE", _default_log_file)
    log_level_name = os.environ.get("QGIS_MCP_LOG_LEVEL", "INFO").upper()
    file_level = getattr(logging, log_level_name, logging.INFO)

    if log_file_raw != "":
        log_file = os.path.expanduser(log_file_raw)
        os.makedirs(os.path.dirname(log_file), exist_ok=True)
        file_handler = RotatingFileHandler(log_file, maxBytes=5 * 1024 * 1024, backupCount=3)
        file_handler.setLevel(file_level)
        file_handler.setFormatter(fmt)
        _logger.addHandler(file_handler)
        # Set logger level to the minimum of both handler levels
        _logger.setLevel(min(logging.WARNING, file_level))
        _logger.info(f"Log file: {log_file}")
    else:
        _logger.setLevel(logging.WARNING)

    return _logger


logger = _setup_logging()


# ---------------------------------------------------------------------------
# Instance configuration
# ---------------------------------------------------------------------------

DEFAULT_INSTANCE = "default"
_INSTANCE_NAME_RE = re.compile(r"^[A-Za-z0-9_-]+$")


def _parse_port(raw: str, context: str) -> int:
    """Parse and range-check a port number, reporting *context* on failure."""
    try:
        port = int(raw)
        if not 1 <= port <= 65535:
            raise ValueError("out of range")
    except ValueError as exc:
        raise ValueError(f"{context} must be an integer 1-65535, got: {raw!r}") from exc
    return port


def parse_instances(spec: str, default_host: str = DEFAULT_HOST) -> dict[str, tuple[str, int]]:
    """Parse a ``QGIS_MCP_INSTANCES`` string into ``{name: (host, port)}``.

    Format: comma-separated ``name=port`` or ``name=host:port`` entries, e.g.
    ``default=9876,b=9877`` or ``lab=192.168.1.5:9876``; an IPv6 host goes in
    brackets, ``v6=[::1]:9876``. Instance names match
    ``[A-Za-z0-9_-]+``. Entries without a host use *default_host* (which the
    caller takes from ``QGIS_MCP_HOST``). Insertion order is preserved.
    """
    instances: dict[str, tuple[str, int]] = {}
    for raw_entry in spec.split(","):
        entry = raw_entry.strip()
        if not entry:
            continue
        name, sep, target = entry.partition("=")
        name = name.strip()
        target = target.strip()
        if not sep or not target:
            raise ValueError(
                "QGIS_MCP_INSTANCES entries must be 'name=port' or 'name=host:port', "
                f"got: {entry!r}"
            )
        if not _INSTANCE_NAME_RE.match(name):
            raise ValueError(
                f"QGIS_MCP_INSTANCES instance name must match [A-Za-z0-9_-]+, got: {name!r}"
            )
        if name in instances:
            raise ValueError(f"QGIS_MCP_INSTANCES has a duplicate instance name: {name!r}")
        if ":" in target:
            host, _, port_raw = target.rpartition(":")
            host = host.strip().removeprefix("[").removesuffix("]") or default_host
        else:
            host, port_raw = default_host, target
        port = _parse_port(port_raw.strip(), f"QGIS_MCP_INSTANCES port for {name!r}")
        instances[name] = (host, port)
    if not instances:
        raise ValueError("QGIS_MCP_INSTANCES is set but lists no instances")
    return instances


def get_instances() -> dict[str, tuple[str, int]]:
    """Resolve the configured QGIS instances from the environment.

    When ``QGIS_MCP_INSTANCES`` is unset or empty, exactly one instance named
    ``default`` is defined from ``QGIS_MCP_HOST``/``QGIS_MCP_PORT`` - so
    single-instance setups behave exactly as before. Read on every call (rather
    than cached at import) so the environment stays the single source of truth.
    """
    default_host = os.environ.get("QGIS_MCP_HOST", DEFAULT_HOST)
    spec = os.environ.get("QGIS_MCP_INSTANCES", "").strip()
    if spec:
        return parse_instances(spec, default_host)
    port = _parse_port(os.environ.get("QGIS_MCP_PORT", str(DEFAULT_PORT)), "QGIS_MCP_PORT")
    return {DEFAULT_INSTANCE: (default_host, port)}


def _unknown_instance_error(name: str, instances: dict[str, tuple[str, int]]) -> ValueError:
    """Build the error raised for an instance name that is not configured."""
    valid = ", ".join(instances) or "(none)"
    return ValueError(f"Unknown QGIS instance: {name!r}. Configured instances: {valid}")


def implicit_instance(instances: dict[str, tuple[str, int]]) -> str:
    """The instance a call with no explicit name is routed to.

    ``default`` when it exists, otherwise the FIRST configured entry - dict
    insertion order, which is the order written in ``QGIS_MCP_INSTANCES``.
    Without this fallback the natural config ``a=9876,b=9877`` would break every
    instance-less call, and instance-less is how tools are overwhelmingly
    invoked; requiring one entry to be literally named ``default`` is a trap
    rather than a safeguard.
    """
    if DEFAULT_INSTANCE in instances:
        return DEFAULT_INSTANCE
    return next(iter(instances))


def resolve_instance(instance: str | None) -> str:
    """Validate an instance name; ``None`` resolves per :func:`implicit_instance`."""
    instances = get_instances()
    if not instances:
        raise ValueError("No QGIS instances configured - check QGIS_MCP_INSTANCES")
    name = instance or implicit_instance(instances)
    if name not in instances:
        raise _unknown_instance_error(name, instances)
    return name


# ---------------------------------------------------------------------------
# Persistent connection management (one pooled connection per instance)
# ---------------------------------------------------------------------------

_qgis_connections: dict[str, QgisMCPClient] = {}
_connection_validated_at: dict[str, float] = {}
_CONNECTION_TTL: float = 5.0  # seconds between getpeername() validations
# One lock per instance: concurrent asyncio.to_thread calls to the SAME instance
# must not interleave frames on its shared socket, but two instances have
# separate sockets and must not serialize against each other.
_qgis_locks: dict[str, threading.Lock] = {}
_locks_guard = threading.Lock()  # guards creation of entries in _qgis_locks


def _get_instance_lock(instance: str) -> threading.Lock:
    """Return the socket lock for *instance*, creating it on first use."""
    with _locks_guard:
        lock = _qgis_locks.get(instance)
        if lock is None:
            lock = threading.Lock()
            _qgis_locks[instance] = lock
        return lock


def get_qgis_connection(instance: str = DEFAULT_INSTANCE) -> QgisMCPClient:
    """Get or create the persistent QGIS connection for *instance*.

    Uses a TTL cache for connection validation: getpeername() is only
    called at most once per _CONNECTION_TTL seconds, avoiding a syscall
    on every tool invocation. The TTL is tracked per instance.
    """
    conn = _qgis_connections.get(instance)
    if conn is not None:
        now = time.monotonic()
        if now - _connection_validated_at.get(instance, 0.0) < _CONNECTION_TTL:
            return conn
        try:
            conn.socket.getpeername()
            _connection_validated_at[instance] = now
            return conn
        except Exception:
            logger.warning(
                "Existing connection to instance %r is no longer valid, reconnecting", instance
            )
            with contextlib.suppress(Exception):
                conn.disconnect()
            _qgis_connections.pop(instance, None)
            _connection_validated_at.pop(instance, None)

    instances = get_instances()
    if instance not in instances:
        raise _unknown_instance_error(instance, instances)
    host, port = instances[instance]

    conn = QgisMCPClient(host=host, port=port)
    if not conn.connect():
        # Chain the underlying error so _send_sync can tell a refusal (nothing
        # listening, retrying is pointless) from a timeout (host may be slow).
        raise ConnectionError(
            f"Could not connect to QGIS instance {instance!r} at {host}:{port}. "
            "Make sure the QGIS plugin is running."
        ) from conn.last_error
    _qgis_connections[instance] = conn
    _connection_validated_at[instance] = time.monotonic()
    logger.info(f"Created new persistent connection to QGIS instance {instance!r} at {host}:{port}")
    return conn


def _probe_instance(instance: str, host: str, port: int, timeout: float = 1.0) -> bool:
    """Return True when *instance* currently accepts a socket connection.

    Always a fresh short-timeout TCP connection, closed immediately. The pooled
    socket cannot answer this: getpeername() keeps reporting the address after
    the peer has gone away, so a closed QGIS window would still read as
    reachable. Deliberately not _send_sync(): its first-connect retry schedule
    would make listing a single unreachable instance take ~11s.
    """
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


# ---------------------------------------------------------------------------
# Helper: send command, unwrap envelope, raise on error
# ---------------------------------------------------------------------------


def _invalidate_connection(instance: str = DEFAULT_INSTANCE) -> None:
    """Force-close the cached connection for *instance* so the next call reconnects."""
    conn = _qgis_connections.pop(instance, None)
    if conn is not None:
        with contextlib.suppress(Exception):
            conn.disconnect()
    _connection_validated_at.pop(instance, None)


_CONNECTION_ERRORS = (OSError, ConnectionError)
_MAX_RETRIES = 3
_RETRY_DELAYS = (0.5, 1.0)  # seconds between retries (last retry has no delay after)
# First-connect retries: more patient since QGIS/plugin may still be starting
_FIRST_CONNECT_RETRIES = 5
_FIRST_CONNECT_DELAYS = (1.0, 2.0, 3.0, 5.0)  # escalating backoff
_first_connected: set[str] = set()  # instance names that have connected at least once


class InstanceBusy(TimeoutError):
    """_send_sync gave up waiting for the instance lock; nothing was sent."""


def _is_refusal(exc: Exception) -> bool:
    """True when the host actively refused, i.e. nothing is listening on that port.

    get_qgis_connection() chains the client's error, so check the cause as well as
    the exception itself.
    """
    return isinstance(exc, ConnectionRefusedError) or isinstance(
        exc.__cause__, ConnectionRefusedError
    )


def _retry_schedule(retries: int | None) -> tuple[int, list[float]]:
    """Return (attempts, delays) for a send: see _send_sync for the reasoning."""
    if retries is not None:
        return max(1, retries), _RETRY_DELAYS
    if _first_connected:
        return _MAX_RETRIES, _RETRY_DELAYS
    return _FIRST_CONNECT_RETRIES, _FIRST_CONNECT_DELAYS


def _send_sync(
    command_type: str,
    params: dict | None = None,
    timeout: int = TIMEOUT_DEFAULT,
    instance: str | None = None,
    retries: int | None = None,
    lock_timeout: float | None = None,
) -> dict:
    """Send a command synchronously to *instance* and return the unwrapped result.

    ``instance=None`` resolves per :func:`implicit_instance` - the entry named
    ``default`` when present, otherwise the first one configured. Holds that
    instance's lock for the entire send+recv cycle so that concurrent
    asyncio.to_thread calls cannot interleave frames on its shared socket; other
    instances are unaffected.

    Retries on connection/socket errors with increasing delays. The patient
    schedule applies only while ``_first_connected`` is empty: nothing has
    answered yet, so QGIS or the plugin may still be starting and waiting is
    right. Once any instance has connected the stack is demonstrably up, so an
    unreachable instance is a closed window rather than a slow start and the
    short schedule applies. Keying this off the first connection to *any*
    instance rather than to this one keeps a routine call to a closed instance
    from costing ~21s every single time.

    ``retries`` overrides that schedule. Pass 1 for calls that must stay quick and
    have nothing to gain from waiting - listing instances, for one, where the
    whole point is a fast answer about each one's current state.

    ``lock_timeout`` bounds the wait for the instance lock (default: forever);
    past it :class:`InstanceBusy` is raised and nothing is sent.
    """
    name = resolve_instance(instance)
    last_exc: Exception | None = None

    max_retries, delays = _retry_schedule(retries)

    lock = _get_instance_lock(name)
    if not lock.acquire(timeout=-1 if lock_timeout is None else lock_timeout):
        raise InstanceBusy(f"Instance {name!r} is busy with another command from this server")
    with contextlib.ExitStack() as stack:
        stack.callback(lock.release)
        for attempt in range(max_retries):
            try:
                qgis = get_qgis_connection(name)
                result = qgis.send_command(command_type, params, timeout=timeout)
                _first_connected.add(name)
                break
            except _CONNECTION_ERRORS as exc:
                last_exc = exc
                _invalidate_connection(name)
                if isinstance(exc, (CommandTimeout, ResponseRejected)):
                    # QGIS has (or may have) run the command; only the response
                    # was lost - timed out, unreadable, or the connection dropped
                    # after the send (ResponseLost). Retrying would run it a
                    # second time: the layer added twice, the file written twice.
                    # A slow *connect*, or a socket found closed before sending,
                    # is a plain ConnectionError and keeps its retries.
                    logger.warning(
                        "Command %r lost its response on instance %r - not retrying (%s)",
                        command_type,
                        name,
                        exc,
                    )
                    raise
                if _first_connected and _is_refusal(exc):
                    # The host answered: nothing is listening on that port. Another
                    # instance has already connected, so this is a closed QGIS
                    # window rather than a slow start, and retrying only repeats
                    # the OS's ~2s refusal latency. Fail on the first attempt.
                    logger.warning(
                        "Instance %r refused the connection - not retrying (%s)", name, exc
                    )
                    raise
                if attempt < max_retries - 1:
                    delay = delays[min(attempt, len(delays) - 1)]
                    logger.warning(
                        "Connection error on instance %r (%s), retrying in %.1fs (attempt %d/%d)",
                        name,
                        exc,
                        delay,
                        attempt + 1,
                        max_retries,
                    )
                    time.sleep(delay)
                else:
                    logger.error(
                        "Connection to instance %r failed after %d attempts: %s",
                        name,
                        max_retries,
                        exc,
                    )
                    raise
        else:
            raise last_exc  # type: ignore[misc]  # unreachable, but satisfies type checker

    if not result or result.get("status") == "error":
        raise ToolError(result.get("message", "Command failed") if result else "No response")
    return result.get("result", {})


def _get_error_hint(message: str) -> str | None:
    """Return a helpful hint based on common QGIS/MCP error messages."""
    msg = message.lower()
    if "not found" in msg and "layer" in msg:
        return "Try calling 'get_layers' to see all valid layer IDs."
    if "field" in msg and "not found" in msg:
        return "Check the layer schema using 'qgis://layers/{layer_id}/schema'."
    if "crs" in msg or "projection" in msg:
        return "Verify CRS strings (e.g., 'EPSG:4326') or use 'transform_coordinates'."
    if "connection" in msg or "refused" in msg:
        return "Ensure the QGIS MCP plugin is started (Plugins > QGIS MCP > Start Server)."
    if "timeout" in msg:
        return "The operation took too long. For large renders or processing, this is expected."
    return None


async def _send(
    command_type: str,
    params: dict | None = None,
    timeout: int = TIMEOUT_DEFAULT,
    instance: str | None = None,
    retries: int | None = None,
    lock_timeout: float | None = None,
) -> dict:
    """Send a command via asyncio.to_thread to avoid blocking the event loop.

    Every failure leaves as a ToolError: mcp >= 2.1 replaces any other
    exception's text with a bare "Error executing tool <name>". The original
    stays reachable as ``__cause__``.
    """
    try:
        return await asyncio.to_thread(
            _send_sync, command_type, params, timeout, instance, retries, lock_timeout
        )
    except Exception as exc:
        message = str(exc)
        # ResponseLost already says what to do; the generic "connection" hint
        # (start the plugin) would point at the wrong thing.
        hint = None if isinstance(exc, ResponseLost) else _get_error_hint(message)
        if hint:
            logger.warning(f"Error hint added for: {message}")
            message = f"{message}\n\nHINT: {hint}"
        elif isinstance(exc, ToolError):
            raise
        raise ToolError(message) from exc


# ---------------------------------------------------------------------------
# Helper: elicit confirmation for destructive operations
# ---------------------------------------------------------------------------


class _ConfirmSchema(BaseModel):
    """Response schema for destructive-operation confirmation."""

    confirm: bool = Field(description="Confirm this operation")


async def _confirm_destructive(ctx: Context, message: str) -> bool:
    """Ask user for confirmation before destructive operation.

    Returns True if client doesn't support elicitation (fail-open), since
    the tool is already marked destructive via ToolAnnotations and the client
    can gate execution at the tool-call level. Raises ToolError if the
    request could not be delivered at all (fail-closed) - client capability is
    unknown in that case, so proceeding would silently defeat the confirmation
    gate the caller explicitly opted into.

    Skipped by default: MCP clients gate destructive tool calls themselves
    (helped by the destructiveHint annotation), so eliciting here is a second
    prompt for the same call - and two prompts train click-through, which makes
    the client's own prompt worse. Set ``QGIS_MCP_AUTO_CONFIRM=0`` (or false/no/
    off) to elicit anyway, for a client that runs tools unattended. Read per
    call so a long-lived server honors changes.
    """
    if os.environ.get("QGIS_MCP_AUTO_CONFIRM", "").strip().lower() not in {
        "0",
        "false",
        "no",
        "off",
    }:
        return True
    try:
        response = await ctx.elicit(message=message, schema=_ConfirmSchema)
    except NoBackChannelError as e:
        # The client may well support elicitation - this connection just has no
        # channel for server-initiated requests (protocol 2026-07-28 per-request
        # dispatch, stateless or JSON-response streamable HTTP). We were never
        # able to ask, so - unlike genuine "client doesn't support elicitation" -
        # fail closed: QGIS_MCP_AUTO_CONFIRM=0 means the operator wants a gate.
        raise ToolError(
            "Cannot confirm destructive operation: this connection has no "
            "back-channel for server-initiated requests, so the confirmation "
            "prompt cannot be sent. Unset QGIS_MCP_AUTO_CONFIRM to rely on the "
            "client's own destructive-tool gate instead."
        ) from e
    except McpError:
        # Client doesn't support elicitation - proceed (fail-open).
        # The destructive ToolAnnotations hint lets clients gate at call time.
        # Only McpError is caught: a malformed elicit() call must not read as
        # "unsupported" and silently skip every confirmation (#27).
        logger.info("Elicitation not supported by client, proceeding with operation")
        return True
    return response.action == "accept" and bool(response.data and response.data.confirm)


# ---------------------------------------------------------------------------
# Server lifespan
# ---------------------------------------------------------------------------


@asynccontextmanager
async def server_lifespan(server: FastMCP) -> AsyncIterator[dict[str, Any]]:
    """Manage server startup and shutdown lifecycle.

    Uses lazy connection: does NOT connect to QGIS on startup.
    The first tool call triggers connection via _send_sync()'s retry loop,
    which is more robust (handles QGIS still starting, plugin not yet enabled).
    """
    try:
        targets = ", ".join(f"{n}={h}:{p}" for n, (h, p) in get_instances().items())
    except ValueError as exc:
        # Don't fail startup on a bad config - surface it on the first tool call,
        # matching the previous behaviour for an invalid QGIS_MCP_PORT.
        targets = f"<invalid instance configuration: {exc}>"
    logger.info(f"QgisMCPServer starting up (will connect on first call to: {targets})")
    try:
        yield {}
    finally:
        for name in list(_qgis_connections):
            logger.info(f"Disconnecting from QGIS instance {name!r} on shutdown")
            _invalidate_connection(name)
        logger.info("QgisMCPServer shut down")


mcp = FastMCP(
    name="Qgis_mcp",
    instructions="QGIS integration through the Model Context Protocol. "
    "Use tools for actions, resources for read-only data, prompts for workflows.",
    lifespan=server_lifespan,
)


# ---------------------------------------------------------------------------
# Resource Cache for large results
# ---------------------------------------------------------------------------

_CACHE_MAX_ENTRIES = 32
# Bounded and ordered: entries are never read back in most sessions, so an
# unbounded dict would hold every large result until the process exits.
_resource_cache: OrderedDict[str, str] = OrderedDict()


def _cache_as_resource(data: Any) -> str:
    """Generate a random ID, store data as JSON, and return a URI."""
    cache_id = secrets.token_hex(8)
    _resource_cache[cache_id] = json.dumps(data)
    while len(_resource_cache) > _CACHE_MAX_ENTRIES:
        _resource_cache.popitem(last=False)
    return f"qgis://cache/{cache_id}"


@mcp.resource("qgis://cache/{cache_id}", name="cached_resource", description="Cached large result")
def cached_resource(cache_id: str) -> str:
    """Register an MCP resource handler for cached data."""
    if cache_id not in _resource_cache:
        raise ToolError(f"Cache ID not found: {cache_id}")
    return _resource_cache[cache_id]


# ===========================================================================
# MCP TOOLS
# ===========================================================================

# --- Connectivity & Info ---


@mcp.tool(
    title="Ping",
    annotations=ToolAnnotations(readOnlyHint=True),
    description="Check connectivity to the QGIS plugin server. Returns pong if connected.",
    structured_output=True,
)
async def ping(ctx: Context, instance: str | None = None) -> dict[str, Any]:
    return await _send("ping", instance=instance)


@mcp.tool(
    title="Diagnose",
    annotations=ToolAnnotations(readOnlyHint=True),
    description="Run diagnostic checks on the QGIS MCP stack. Reports QGIS version, "
    "plugin/server version match, processing providers, connected clients, and project status.",
    structured_output=True,
)
async def diagnose(ctx: Context, instance: str | None = None) -> dict[str, Any]:
    """Check health of the full MCP ↔ QGIS chain."""
    await ctx.info("Running diagnostics...")
    result = await _send("diagnose", instance=instance)
    return enrich_diagnose(result)


_IDENTITY_TIMEOUT = 5  # seconds; listing must stay quick even if one QGIS is busy


async def _no_identity() -> dict[str, Any]:
    """Identity placeholder for an instance that is not reachable."""
    return {}


async def _instance_identity(instance: str) -> dict[str, Any]:
    """Which QGIS actually answers on *instance*, so a name can be verified.

    Ports are not identity: two windows of the same version on the same profile
    look alike from the outside. get_qgis_info reports the pid and window title,
    which do distinguish them. One round-trip and no retries - the same reasoning
    as _probe_instance, whose comment warns that the retry schedule would make
    listing cost ~11s. A failure here must not fail the listing either: an
    instance that answered the probe but not this is still usefully reachable.
    """
    try:
        info = await _send(
            "get_qgis_info",
            timeout=_IDENTITY_TIMEOUT,
            instance=instance,
            retries=1,
            lock_timeout=_IDENTITY_TIMEOUT,
        )
    except ToolError as exc:
        if isinstance(exc.__cause__, InstanceBusy):
            # A long call from this server holds the socket; it is QGIS, just busy.
            return {"busy": True}
        logger.warning("Could not identify instance %r: %s", instance, exc)
        return {}
    except Exception as exc:
        logger.warning("Could not identify instance %r: %s", instance, exc)
        return {}

    profile_folder = info.get("profile_folder") or ""
    identity = {
        "qgis_version": info.get("qgis_version"),
        # Basename is what a human reads; the full path disambiguates two profiles
        # with the same name under different roots.
        "profile": os.path.basename(profile_folder.replace("\\", "/").rstrip("/")) or None,
        "profile_folder": profile_folder or None,
    }
    for key in ("pid", "window_title"):  # absent on plugins older than 0.9.0
        if info.get(key) is not None:
            identity[key] = info[key]
    return {key: value for key, value in identity.items() if value is not None}


@mcp.tool(
    title="List QGIS Instances",
    annotations=ToolAnnotations(readOnlyHint=True),
    description="List the configured QGIS instances: name, host, port, reachability, and - for "
    "each reachable one - which QGIS actually answered (version, process id, window title, "
    "profile). Use it to confirm a name maps to the window you mean before writing to it. Pass a "
    "name as the 'instance' argument of any other tool to target that QGIS window; omitting it "
    "targets the instance named 'default', or the first one listed when no instance is called "
    "'default'.",
    structured_output=True,
)
async def list_qgis_instances(ctx: Context) -> dict[str, Any]:
    try:
        instances = get_instances()
    except ValueError as exc:
        raise ToolError(str(exc)) from exc
    reachable = await asyncio.gather(
        *(
            asyncio.to_thread(_probe_instance, name, host, port)
            for name, (host, port) in instances.items()
        )
    )
    identities = await asyncio.gather(
        *(
            _instance_identity(name) if ok else _no_identity()
            for name, ok in zip(instances, reachable, strict=True)
        )
    )
    entries = []
    for (name, (host, port)), ok, identity in zip(
        instances.items(), reachable, identities, strict=True
    ):
        entry = {"name": name, "host": host, "port": port, "reachable": ok, **identity}
        if ok and not identity:
            # Accepting a connection is all the probe checks, and any program on
            # the port passes it (Blender's MCP add-on also defaults to 9876).
            entry["note"] = (
                "Accepted the connection but did not answer as QGIS: it may be busy, "
                "or another program holds this port."
            )
        entries.append(entry)
    return {
        "instances": entries,
        # The name a call with no `instance` argument actually resolves to - not
        # the constant "default", which would be a lie whenever no entry carries
        # that name. This is the field an agent reads to learn where its
        # instance-less calls land, so it has to be the resolved value.
        "implicit_instance": implicit_instance(instances),
        "count": len(instances),
    }


@mcp.tool(
    title="Get QGIS Info",
    annotations=ToolAnnotations(readOnlyHint=True),
    description="Get QGIS version, profile path, and plugin count.",
    structured_output=True,
)
async def get_qgis_info(ctx: Context, instance: str | None = None) -> dict[str, Any]:
    return await _send("get_qgis_info", instance=instance)


@mcp.tool(
    title="Get Project Info",
    annotations=ToolAnnotations(readOnlyHint=True),
    description="Get current project metadata: filename, title, CRS, layer count, and summary of layers.",
    structured_output=True,
)
async def get_project_info(ctx: Context, instance: str | None = None) -> dict[str, Any]:
    return await _send("get_project_info", instance=instance)


# --- Project Management ---


@mcp.tool(
    title="Load Project",
    annotations=ToolAnnotations(destructiveHint=True),
    description="Load a QGIS project from a .qgs/.qgz file path. Replaces the open project; "
    "unsaved changes to it are lost. Layers whose source is missing are kept as unavailable "
    "and listed in 'unavailable_layers'.",
)
async def load_project(ctx: Context, path: str, instance: str | None = None) -> list:
    await ctx.info(f"Loading project: {path}")
    result = await _send("load_project", {"path": path}, instance=instance)
    return make_project_response(result)


@mcp.tool(
    title="Create New Project",
    annotations=ToolAnnotations(destructiveHint=True),
    description="Create a new empty QGIS project and save it to the given path. Replaces the "
    "open project; unsaved changes to it are lost.",
)
async def create_new_project(ctx: Context, path: str, instance: str | None = None) -> list:
    result = await _send("create_new_project", {"path": path}, instance=instance)
    return make_project_response(result)


@mcp.tool(
    title="Save Project",
    annotations=ToolAnnotations(idempotentHint=True),
    description="Save the current project. Optionally specify a new path.",
)
async def save_project(ctx: Context, path: str | None = None, instance: str | None = None) -> dict:
    params = {}
    if path:
        params["path"] = path
    return await _send("save_project", params, instance=instance)


# --- Session: checkpoints and replay ---


@mcp.tool(
    title="Create Checkpoint",
    description="Snapshot the whole project (layers, styles, labels, layouts, map themes, "
    "variables, and the features of memory layers) so restore_checkpoint can return to it. "
    "Take one before a sequence of changes you may want to undo. The user's project file is "
    "not touched. Data in files and databases is not copied, and uncommitted edits are "
    "listed under 'uncommitted_edits' because the checkpoint does not hold them. The last 20 "
    "are kept, until the plugin's server stops.",
)
async def create_checkpoint(
    ctx: Context, name: str | None = None, instance: str | None = None
) -> dict:
    params = {"name": name} if name else {}
    return await _send("create_checkpoint", params, timeout=TIMEOUT_LONG, instance=instance)


@mcp.tool(
    title="List Checkpoints",
    annotations=ToolAnnotations(readOnlyHint=True),
    description="List the project checkpoints: id, name, creation time, layer count.",
    structured_output=True,
)
async def list_checkpoints(ctx: Context, instance: str | None = None) -> dict[str, Any]:
    return await _send("list_checkpoints", instance=instance)


@mcp.tool(
    title="Restore Checkpoint",
    annotations=ToolAnnotations(destructiveHint=True),
    description="Put the project back as it was at a checkpoint: every change since, and any "
    "uncommitted edit, is discarded. The project keeps its file name and is left unsaved. "
    "Memory layer features come back with new feature ids. Layers whose source is missing "
    "are kept as unavailable and listed in 'unavailable_layers'. "
    "export_session afterwards replays the restored state, not the undone steps.",
)
async def restore_checkpoint(ctx: Context, checkpoint_id: str, instance: str | None = None) -> dict:
    return await _send(
        "restore_checkpoint",
        {"checkpoint_id": checkpoint_id},
        timeout=TIMEOUT_LONG,
        instance=instance,
    )


@mcp.tool(
    title="Export Session Script",
    description="Every command that changed something in this QGIS since the plugin's server "
    "started (read-only calls left out), as a Python script that replays them from the QGIS "
    "Python console. Layer ids are remapped on replay. Returns the script, or writes it to "
    "'path' and returns the path. clear: start a new journal afterwards. Commands from every "
    "connected client are in it; a restore_checkpoint rewinds it.",
)
async def export_session(
    ctx: Context,
    path: str | None = None,
    clear: bool = False,
    instance: str | None = None,
) -> dict:
    params: dict[str, Any] = {}
    if path:
        params["path"] = path
    if clear:
        params["clear"] = True
    return await _send("export_session", params, instance=instance)


# --- Layer Management ---


@mcp.tool(
    title="Get Layers",
    annotations=ToolAnnotations(readOnlyHint=True),
    description="List layers in the current project with IDs, names, types, visibility, and type-specific info. "
    "Use limit/offset for pagination. Response includes total_count.",
    structured_output=True,
)
async def get_layers(
    ctx: Context,
    limit: int = 50,
    offset: int = 0,
    instance: str | None = None,
) -> dict[str, Any]:
    return await _send("get_layers", {"limit": limit, "offset": offset}, instance=instance)


@mcp.tool(
    title="Add Vector Layer",
    description="Add a vector layer (shapefile, GeoJSON, GeoPackage, etc.) to the project.",
)
async def add_vector_layer(
    ctx: Context,
    path: str,
    provider: str = "ogr",
    name: str | None = None,
    instance: str | None = None,
) -> list:
    params = {"path": path, "provider": provider}
    if name:
        params["name"] = name
    result = await _send("add_vector_layer", params, instance=instance)
    return make_layer_response(result)


@mcp.tool(
    title="Add Raster Layer", description="Add a raster layer (GeoTIFF, etc.) to the project."
)
async def add_raster_layer(
    ctx: Context,
    path: str,
    provider: str = "gdal",
    name: str | None = None,
    instance: str | None = None,
) -> list:
    params = {"path": path, "provider": provider}
    if name:
        params["name"] = name
    result = await _send("add_raster_layer", params, instance=instance)
    return make_layer_response(result)


@mcp.tool(
    title="Remove Layer",
    annotations=ToolAnnotations(destructiveHint=True),
    description="Remove a layer from the project by its layer ID. This is irreversible.",
)
async def remove_layer(ctx: Context, layer_id: str, instance: str | None = None) -> dict:
    if not await _confirm_destructive(ctx, f"Remove layer {layer_id}? This cannot be undone."):
        return {"ok": False, "message": "Cancelled by user"}
    return await _send("remove_layer", {"layer_id": layer_id}, instance=instance)


@mcp.tool(
    title="Find Layer",
    annotations=ToolAnnotations(readOnlyHint=True),
    description="Find layers by name pattern. Supports fnmatch wildcards (e.g. 'roads*') "
    "and substring matching.",
    structured_output=True,
)
async def find_layer(
    ctx: Context,
    name_pattern: str,
    instance: str | None = None,
) -> dict[str, Any]:
    return await _send("find_layer", {"name_pattern": name_pattern}, instance=instance)


@mcp.tool(
    title="Create Memory Layer",
    description="Create a new in-memory vector layer. geometry_type: Point, LineString, Polygon, "
    "MultiPoint, MultiLineString, MultiPolygon. fields: [{name, type}] where "
    "type is integer, double, string, date, datetime.",
)
async def create_memory_layer(
    ctx: Context,
    name: str,
    geometry_type: str,
    crs: str = "EPSG:4326",
    fields: list[dict] | None = None,
    instance: str | None = None,
) -> list:
    params = {"name": name, "geometry_type": geometry_type, "crs": crs}
    if fields:
        params["fields"] = fields
    result = await _send("create_memory_layer", params, instance=instance)
    return make_layer_response(result, fallback_name=name)


# --- Layer Visibility & Navigation ---


@mcp.tool(
    title="Set Layer Visibility",
    annotations=ToolAnnotations(idempotentHint=True),
    description="Set a layer's visibility in the layer tree (show/hide on map).",
)
async def set_layer_visibility(
    ctx: Context,
    layer_id: str,
    visible: bool,
    instance: str | None = None,
) -> dict:
    return await _send(
        "set_layer_visibility", {"layer_id": layer_id, "visible": visible}, instance=instance
    )


@mcp.tool(
    title="Zoom to Layer",
    annotations=ToolAnnotations(idempotentHint=True),
    description="Zoom the map canvas to the full extent of the specified layer.",
)
async def zoom_to_layer(ctx: Context, layer_id: str, instance: str | None = None) -> dict:
    return await _send("zoom_to_layer", {"layer_id": layer_id}, instance=instance)


# --- Feature Access ---


@mcp.tool(
    title="Get Layer Features",
    annotations=ToolAnnotations(readOnlyHint=True),
    description="Get features from a vector layer. Flat dicts: _fid + attributes at top level. "
    "expression filter (QGIS, e.g. "
    '"name = \'Berlin\'", "population > 1000000"), limit (max 50, larger is refused; default 10), offset for paging, '
    "optional geometry in _geometry key. feature_count is the layer total; matched is the "
    "count after the expression filter.",
    structured_output=True,
)
async def get_layer_features(
    ctx: Context,
    layer_id: str,
    limit: int | None = None,
    offset: int = 0,
    expression: str | None = None,
    include_geometry: bool = False,
    instance: str | None = None,
) -> dict[str, Any]:
    if limit is not None and (refusal := feature_limit_error(limit)):
        raise ToolError(refusal)
    params = with_optional(
        {"layer_id": layer_id, "offset": offset, "include_geometry": include_geometry},
        limit=limit,
    )
    if expression:
        params["expression"] = expression
    result = await _send("get_layer_features", params, instance=instance)

    # Large Results to Resources (Task 9). Keyed off what came back, not what was
    # asked for: a limit of 50 that matched 3 features is not a large result.
    if len(result.get("features", [])) > 20:
        uri = _cache_as_resource(result["features"])
        result["features_resource"] = uri
        result["_hint"] = f"Result contains many features. You can also access them via {uri}"

    return result


@mcp.tool(
    title="Get Field Statistics",
    annotations=ToolAnnotations(readOnlyHint=True),
    description="Compute aggregate statistics (count, sum, mean, min, max, stdev) for a numeric field. "
    "For non-numeric fields returns count and distinct values.",
    structured_output=True,
)
async def get_field_statistics(
    ctx: Context,
    layer_id: str,
    field_name: str,
    instance: str | None = None,
) -> dict[str, Any]:
    return await _send(
        "get_field_statistics", {"layer_id": layer_id, "field_name": field_name}, instance=instance
    )


# --- Feature Editing ---


@mcp.tool(
    title="Add Features",
    annotations=ToolAnnotations(destructiveHint=True),
    description="Add features to a vector layer. Each feature: {attributes: {field: value}, "
    "geometry_wkt: 'POINT(1 2)'}. geometry_wkt is in the layer's CRS, or in crs when given "
    "(it is then reprojected). A geometry type the layer cannot hold is refused; invalid "
    "geometry or 2D on a Z layer comes back in warnings. Returns count of added features.",
)
async def add_features(
    ctx: Context,
    layer_id: str,
    features: list[dict],
    crs: str | None = None,
    instance: str | None = None,
) -> dict:
    params: dict[str, Any] = {"layer_id": layer_id, "features": features}
    if crs:
        params["crs"] = crs
    return await _send("add_features", params, instance=instance)


@mcp.tool(
    title="Update Features",
    annotations=ToolAnnotations(destructiveHint=True),
    description="Update feature attributes. updates: [{fid: 1, attributes: {field: value}}]. "
    "Returns count of updated features.",
)
async def update_features(
    ctx: Context,
    layer_id: str,
    updates: list[dict],
    instance: str | None = None,
) -> dict:
    return await _send(
        "update_features", {"layer_id": layer_id, "updates": updates}, instance=instance
    )


@mcp.tool(
    title="Delete Features",
    annotations=ToolAnnotations(destructiveHint=True),
    description="Delete features by feature IDs or expression filter. "
    "Provide either fids (list of ints) or expression (string), not both. Returns requested "
    "and the measured deleted count.",
)
async def delete_features(
    ctx: Context,
    layer_id: str,
    fids: list[int] | None = None,
    expression: str | None = None,
    instance: str | None = None,
) -> dict:
    # `is not None`, so an explicit empty list does not get described as an
    # expression the caller never passed.
    target = f"fids={fids}" if fids is not None else f"expression='{expression}'"
    if not await _confirm_destructive(ctx, f"Delete features from layer {layer_id} ({target})?"):
        return {"ok": False, "message": "Cancelled by user"}
    params = {"layer_id": layer_id}
    if fids is not None:
        params["fids"] = fids
    if expression:
        params["expression"] = expression
    return await _send("delete_features", params, instance=instance)


@mcp.tool(
    title="Update Feature Geometry",
    annotations=ToolAnnotations(destructiveHint=True),
    description="Replace feature geometries. updates: [{fid: 1, geometry_wkt: 'POINT(1 2)'}]. "
    "WKT must be in the layer's CRS. A geometry type the layer cannot hold is refused. "
    "Inside an edit session the change is undoable; "
    "otherwise it is written straight to the data source.",
)
async def update_feature_geometry(
    ctx: Context,
    layer_id: str,
    updates: list[dict],
    instance: str | None = None,
) -> dict:
    return await _send(
        "update_feature_geometry", {"layer_id": layer_id, "updates": updates}, instance=instance
    )


# --- Edit Sessions ---


@mcp.tool(
    title="Start Editing",
    description="Open an edit session on a vector layer. Subsequent add/update/delete calls go to "
    "the undoable edit buffer instead of the data source, until commit_edits or rollback_edits.",
)
async def start_editing(ctx: Context, layer_id: str, instance: str | None = None) -> dict:
    return await _send("start_editing", {"layer_id": layer_id}, instance=instance)


@mcp.tool(
    title="Commit Edits",
    description="Commit the layer's edit buffer to the data source and close the edit session.",
)
async def commit_edits(ctx: Context, layer_id: str, instance: str | None = None) -> dict:
    await ctx.info(f"Committing edits on layer {layer_id}")
    return await _send("commit_edits", {"layer_id": layer_id}, instance=instance)


@mcp.tool(
    title="Rollback Edits",
    annotations=ToolAnnotations(destructiveHint=True),
    description="Discard every uncommitted change on a layer and close the edit session.",
)
async def rollback_edits(ctx: Context, layer_id: str, instance: str | None = None) -> dict:
    if not await _confirm_destructive(
        ctx, f"Discard all uncommitted edits on layer {layer_id}? This cannot be undone."
    ):
        return {"ok": False, "message": "Cancelled by user"}
    return await _send("rollback_edits", {"layer_id": layer_id}, instance=instance)


@mcp.tool(
    title="Get Edit Status",
    annotations=ToolAnnotations(readOnlyHint=True),
    description="Edit state of a layer: editable, modified, undo/redo availability, and the "
    "counts of pending added/deleted/changed features.",
    structured_output=True,
)
async def get_edit_status(
    ctx: Context, layer_id: str, instance: str | None = None
) -> dict[str, Any]:
    return await _send("get_edit_status", {"layer_id": layer_id}, instance=instance)


@mcp.tool(
    title="Undo Edits",
    description="Undo the last edit operations on a layer (its own undo stack). "
    "Returns how many steps were actually undone.",
)
async def undo_edits(
    ctx: Context, layer_id: str, steps: int = 1, instance: str | None = None
) -> dict:
    return await _send("undo_edits", {"layer_id": layer_id, "steps": steps}, instance=instance)


@mcp.tool(
    title="Redo Edits",
    description="Redo previously undone edit operations on a layer.",
)
async def redo_edits(
    ctx: Context, layer_id: str, steps: int = 1, instance: str | None = None
) -> dict:
    return await _send("redo_edits", {"layer_id": layer_id, "steps": steps}, instance=instance)


# --- Selection ---


@mcp.tool(
    title="Select Features",
    annotations=ToolAnnotations(idempotentHint=True),
    description="Select features in a layer by expression or feature IDs (one or the other, "
    "not both).",
)
async def select_features(
    ctx: Context,
    layer_id: str,
    expression: str | None = None,
    fids: list[int] | None = None,
    instance: str | None = None,
) -> dict:
    params = {"layer_id": layer_id}
    if expression:
        params["expression"] = expression
    if fids is not None:
        params["fids"] = fids
    return await _send("select_features", params, instance=instance)


@mcp.tool(
    title="Get Selection",
    annotations=ToolAnnotations(readOnlyHint=True),
    description="Get the current selection for a layer. Returns feature IDs and count.",
    structured_output=True,
)
async def get_selection(ctx: Context, layer_id: str, instance: str | None = None) -> dict[str, Any]:
    return await _send("get_selection", {"layer_id": layer_id}, instance=instance)


@mcp.tool(
    title="Clear Selection",
    annotations=ToolAnnotations(idempotentHint=True),
    description="Clear the selection on a layer.",
)
async def clear_selection(ctx: Context, layer_id: str, instance: str | None = None) -> dict:
    return await _send("clear_selection", {"layer_id": layer_id}, instance=instance)


# --- Symbology ---


@mcp.tool(
    title="Set Layer Style",
    description="Set symbology. style_type: 'single' (one symbol), 'categorized' (unique values), "
    "'graduated' (numeric ranges). field required for categorized/graduated. "
    "color_ramp: QGIS ramp name (e.g. 'Spectral', 'Viridis', 'Blues'). "
    "classes: graduated class count (default 5).",
)
async def set_layer_style(
    ctx: Context,
    layer_id: str,
    style_type: str,
    field: str | None = None,
    classes: int = 5,
    color_ramp: str = "Spectral",
    instance: str | None = None,
) -> dict:
    params = {
        "layer_id": layer_id,
        "style_type": style_type,
        "classes": classes,
        "color_ramp": color_ramp,
    }
    if field:
        params["field"] = field
    return await _send("set_layer_style", params, instance=instance)


@mcp.tool(
    title="Set Raster Style",
    description="Set raster symbology. style_type: 'singleband_pseudocolor' (color ramp over one "
    "band), 'singleband_gray', 'multiband_color' (RGB), 'hillshade'. "
    "min_value/max_value default to the band statistics. "
    "color_ramp: QGIS ramp name (e.g. 'Viridis', 'Spectral', 'RdYlGn'). "
    "classification: continuous|equal_interval|quantile. "
    "interpolation: interpolated|discrete|exact. "
    "gradient (gray): black_to_white|white_to_black. "
    "contrast: none|stretch|clip|stretch_clip. "
    "hillshade uses band, azimuth, altitude, z_factor.",
)
async def set_raster_style(
    ctx: Context,
    layer_id: str,
    style_type: str,
    band: int = 1,
    color_ramp: str = "Viridis",
    classes: int = 5,
    min_value: float | None = None,
    max_value: float | None = None,
    classification: str = "continuous",
    interpolation: str = "interpolated",
    gradient: str = "black_to_white",
    contrast: str = "stretch",
    red_band: int = 1,
    green_band: int = 2,
    blue_band: int = 3,
    azimuth: float = 315.0,
    altitude: float = 45.0,
    z_factor: float = 1.0,
    instance: str | None = None,
) -> dict:
    return await _send(
        "set_raster_style",
        {
            "layer_id": layer_id,
            "style_type": style_type,
            "band": band,
            "color_ramp": color_ramp,
            "classes": classes,
            "min_value": min_value,
            "max_value": max_value,
            "classification": classification,
            "interpolation": interpolation,
            "gradient": gradient,
            "contrast": contrast,
            "red_band": red_band,
            "green_band": green_band,
            "blue_band": blue_band,
            "azimuth": azimuth,
            "altitude": altitude,
            "z_factor": z_factor,
        },
        instance=instance,
    )


# --- Canvas ---


@mcp.tool(
    title="Get Canvas Extent",
    annotations=ToolAnnotations(readOnlyHint=True),
    description="Get the current map canvas extent and CRS.",
    structured_output=True,
)
async def get_canvas_extent(ctx: Context, instance: str | None = None) -> dict[str, Any]:
    return await _send("get_canvas_extent", instance=instance)


@mcp.tool(
    title="Set Canvas Extent",
    annotations=ToolAnnotations(idempotentHint=True),
    description="Set the map canvas extent. Coordinates should be in the specified CRS (default: project CRS).",
)
async def set_canvas_extent(
    ctx: Context,
    xmin: float,
    ymin: float,
    xmax: float,
    ymax: float,
    crs: str | None = None,
    instance: str | None = None,
) -> dict:
    params = {"xmin": xmin, "ymin": ymin, "xmax": xmax, "ymax": ymax}
    if crs:
        params["crs"] = crs
    return await _send("set_canvas_extent", params, instance=instance)


@mcp.tool(
    title="Get Canvas Screenshot",
    annotations=ToolAnnotations(readOnlyHint=True),
    description="Grab a fast screenshot of the current map canvas widget (no re-render). "
    "Returns the image inline. Much faster than render_map.",
)
async def get_canvas_screenshot(ctx: Context, instance: str | None = None) -> list:
    result = await _send("get_canvas_screenshot", instance=instance)
    return [
        ImageContent(
            type="image",
            data=result["base64_data"],
            mimeType="image/png",
            annotations=Annotations(audience=["user", "assistant"], priority=1.0),
        )
    ]


@mcp.tool(
    title="Get 3D Screenshot",
    annotations=ToolAnnotations(readOnlyHint=True),
    description="Capture an OPEN 3D Map View as an inline image. Reuses the open view's "
    "scene + camera, rendered via a print-layout 3D map item (the 2D get_canvas_screenshot "
    "cannot capture the OpenGL 3D view). Requires a 3D map view to be open in QGIS "
    "(View > 3D Map Views > New 3D Map View). view_index selects which view when several "
    "are open; dpi controls output resolution. Optional camera overrides (applied to the "
    "capture only, leaving the live view unchanged): pitch (0 = straight down/top-down, "
    "90 = horizontal/edge-on; ~45 = balanced oblique), heading (compass degrees), "
    "distance (metres).",
)
async def get_3d_screenshot(
    ctx: Context,
    view_index: int = 0,
    dpi: int = 96,
    pitch: float | None = None,
    distance: float | None = None,
    heading: float | None = None,
    instance: str | None = None,
) -> list:
    params: dict[str, Any] = {"view_index": view_index, "dpi": dpi}
    if pitch is not None:
        params["pitch"] = pitch
    if distance is not None:
        params["distance"] = distance
    if heading is not None:
        params["heading"] = heading
    result = await _send("get_3d_screenshot", params, instance=instance)
    return [
        ImageContent(
            type="image",
            data=result["base64_data"],
            mimeType="image/png",
            annotations=Annotations(audience=["user", "assistant"], priority=1.0),
        )
    ]


# --- Raster ---


@mcp.tool(
    title="Get Raster Info",
    annotations=ToolAnnotations(readOnlyHint=True),
    description="Get raster layer info: band count, dimensions, CRS, extent, per-band statistics, nodata values.",
    structured_output=True,
)
async def get_raster_info(
    ctx: Context,
    layer_id: str,
    instance: str | None = None,
) -> dict[str, Any]:
    return await _send("get_raster_info", {"layer_id": layer_id}, instance=instance)


# --- Processing ---


@mcp.tool(
    title="Execute Processing",
    description="Execute a QGIS Processing algorithm. Use get_algorithm_help to discover parameters. "
    "Layer params accept layer IDs or file paths. Set OUTPUT to 'memory:' for temp layers. "
    "timeout: seconds before the algorithm is cancelled (default 55). Raise it for heavy "
    "raster work, or use start_processing_job, which runs in the background with no limit. "
    "load_results: add the algorithm's outputs to the project and list them in "
    "'loaded_layers' (the processing.runAndLoadResults() behaviour). This is the only way "
    "to keep a 'TEMPORARY_OUTPUT'/'memory:' result, which is otherwise discarded when the "
    "run ends. Only vector and raster destinations are loaded, never file or folder ones. "
    "ellipsoid: ellipsoid for distance/area measurements (e.g. 'EPSG:7030' for WGS 84, "
    "'NONE' for planimetric). Default is the open project's ellipsoid.",
)
async def execute_processing(
    ctx: Context,
    algorithm: str,
    parameters: dict,
    timeout: int | None = None,
    load_results: bool = False,
    ellipsoid: str | None = None,
    instance: str | None = None,
) -> dict:
    await ctx.info(f"Running algorithm: {algorithm}")
    await ctx.report_progress(0, 100)
    params: dict[str, Any] = {"algorithm": algorithm, "parameters": parameters}
    if load_results:
        params["load_results"] = True
    if ellipsoid is not None:
        params["ellipsoid"] = ellipsoid
    # Keep the two deadlines ordered: the plugin must give up first so the
    # failure comes back as a real message instead of the client timing out
    # while QGIS keeps grinding on an orphaned job.
    if timeout is None:
        socket_timeout = TIMEOUT_LONG
    else:
        params["timeout"] = timeout
        socket_timeout = int(timeout) + 5
    result = await _send(
        "execute_processing",
        params,
        timeout=socket_timeout,
        instance=instance,
    )
    await ctx.report_progress(100, 100)
    return result


@mcp.tool(
    title="Start Processing Job",
    description="Run a Processing algorithm as a QGIS background task, with no time limit, "
    "and return its job id at once. QGIS stays usable while it runs. Poll "
    "get_processing_job for progress and the result; cancel_processing_job stops it. Use it "
    "instead of execute_processing for anything that may take more than a minute. Same "
    "parameters as execute_processing. A 'TEMPORARY_OUTPUT'/'memory:' vector (feature "
    "sink) output needs load_results=True, since that memory layer ends with the job; "
    "temporary files stay on disk. Algorithms that must "
    "run on QGIS's main thread are refused: use execute_processing for those.",
)
async def start_processing_job(
    ctx: Context,
    algorithm: str,
    parameters: dict,
    load_results: bool = False,
    ellipsoid: str | None = None,
    instance: str | None = None,
) -> dict:
    params: dict[str, Any] = {"algorithm": algorithm, "parameters": parameters}
    if load_results:
        params["load_results"] = True
    if ellipsoid is not None:
        params["ellipsoid"] = ellipsoid
    return await _send("start_processing_job", params, instance=instance)


@mcp.tool(
    title="Get Processing Job",
    annotations=ToolAnnotations(readOnlyHint=True),
    description="State of a background job: 'running' (with progress 0-100), 'succeeded' "
    "(with result, loaded_layers and warnings, as execute_processing returns them), 'failed' "
    "(with error) or 'cancelled'. Omit job_id to list every job.",
    structured_output=True,
)
async def get_processing_job(
    ctx: Context, job_id: str | None = None, instance: str | None = None
) -> dict[str, Any]:
    params = {"job_id": job_id} if job_id else {}
    return await _send("get_processing_job", params, instance=instance)


@mcp.tool(
    title="Cancel Processing Job",
    annotations=ToolAnnotations(idempotentHint=True),
    description="Ask a running background job to stop. Its state turns 'cancelled' once QGIS "
    "has stopped it; outputs it already wrote stay on disk.",
)
async def cancel_processing_job(ctx: Context, job_id: str, instance: str | None = None) -> dict:
    return await _send("cancel_processing_job", {"job_id": job_id}, instance=instance)


@mcp.tool(
    title="List Processing Algorithms",
    annotations=ToolAnnotations(readOnlyHint=True),
    description="Search for processing algorithms by keyword and/or provider. "
    "Returns id, name, provider for each match.",
    structured_output=True,
)
async def list_processing_algorithms(
    ctx: Context,
    search: str | None = None,
    provider: str | None = None,
    instance: str | None = None,
) -> dict[str, Any]:
    params = {}
    if search:
        params["search"] = search
    if provider:
        params["provider"] = provider
    return await _send("list_processing_algorithms", params, instance=instance)


@mcp.tool(
    title="Get Algorithm Help",
    annotations=ToolAnnotations(readOnlyHint=True),
    description="Get detailed help for a processing algorithm: parameters (name, type, optional, default), "
    "outputs, and description.",
    structured_output=True,
)
async def get_algorithm_help(
    ctx: Context,
    algorithm_id: str,
    instance: str | None = None,
) -> dict[str, Any]:
    return await _send("get_algorithm_help", {"algorithm_id": algorithm_id}, instance=instance)


@mcp.tool(
    title="Create Processing Model",
    description=(
        "Build QGIS Processing Model (.model3) from structured spec; save to user models folder, "
        "register in Processing Toolbox. Only call needed: algorithm discovery + param validation "
        "run in the plugin against the live registry, so do NOT call list_processing_algorithms "
        "or get_algorithm_help first. Pass keyword ('buffer') or full id ('native:buffer'); "
        "handler resolves it. Ambiguous hint returns candidate list to refine and retry. Bad "
        "param/output names reported with the valid set.\n\n"
        "Spec:\n"
        "  inputs: [{name, type, description?, default?, optional?, parent_layer? (for field/distance), "
        "options? (for enum)}]. Types: vector, feature_source, raster, field, number, integer, "
        "distance, string, boolean, extent, crs, point, file, folder, enum, multiple_layers.\n"
        "  steps: [{id, algorithm, description?, parameters: {ALG_PARAM: value}}]. algorithm = "
        "keyword or full id. Param values:\n"
        "    '@input_name'     = model input value\n"
        "    '$step_id.OUTPUT' = earlier step output\n"
        "    '=expression'     = QGIS expression ('=$area'). Expression params (FORMULA, "
        "EXPRESSION) get it as text, evaluated per feature; others get its value per run\n"
        "    else              = static literal (number/bool/string/list)\n"
        "  outputs: [{name, from_step, from_output, description?}] = exposed outputs; omit to "
        "expose the last step OUTPUT as 'Result'.\n\n"
        "Name collision appends a suffix (name_2.model3, ...). Response returns the actual "
        "'name', the 'requested_name', and 'resolved_steps' (which algorithm each hint mapped to)."
    ),
    structured_output=True,
)
async def create_processing_model(
    ctx: Context,
    name: str,
    steps: list[dict],
    inputs: list[dict] | None = None,
    outputs: list[dict] | None = None,
    description: str = "",
    group: str = "Models",
    instance: str | None = None,
) -> dict[str, Any]:
    await ctx.info(f"Building Processing model: {name} ({len(steps)} step(s))")
    params: dict[str, Any] = {
        "name": name,
        "steps": steps,
        "description": description,
        "group": group,
    }
    if inputs is not None:
        params["inputs"] = inputs
    if outputs is not None:
        params["outputs"] = outputs
    return await _send("create_processing_model", params, timeout=TIMEOUT_LONG, instance=instance)


@mcp.tool(
    title="List Processing Models",
    annotations=ToolAnnotations(readOnlyHint=True),
    description="List registered Processing models (the 'model' provider). "
    "Returns id, name, group for each. Use run_model to execute one.",
    structured_output=True,
)
async def list_processing_models(ctx: Context, instance: str | None = None) -> dict[str, Any]:
    return await _send("list_processing_models", instance=instance)


@mcp.tool(
    title="Run Model",
    description="Run a Processing model by registered id (e.g. 'model:myflow') or by a "
    ".model3 file path. 'parameters' maps the model's input names to values "
    "(layer ids/paths, numbers, etc.); outputs take the names declared when the model was "
    "built, and an unknown key is refused. ellipsoid: ellipsoid for distance/area measurements "
    "(e.g. 'EPSG:7030' for WGS 84, 'NONE' for planimetric); default is the project's.",
)
async def run_model(
    ctx: Context,
    model: str,
    parameters: dict | None = None,
    ellipsoid: str | None = None,
    instance: str | None = None,
) -> dict:
    await ctx.info(f"Running model: {model}")
    await ctx.report_progress(0, 100)
    params: dict[str, Any] = {"model": model, "parameters": parameters or {}}
    if ellipsoid is not None:
        params["ellipsoid"] = ellipsoid
    result = await _send(
        "run_model",
        params,
        timeout=TIMEOUT_LONG,
        instance=instance,
    )
    await ctx.report_progress(100, 100)
    return result


@mcp.tool(
    title="Get Processing Providers",
    annotations=ToolAnnotations(readOnlyHint=True),
    description="List Processing providers (native, gdal, grass, saga, model, ...) with "
    "algorithm counts and active status. Use to diagnose missing algorithms.",
    structured_output=True,
)
async def get_processing_providers(ctx: Context, instance: str | None = None) -> dict[str, Any]:
    return await _send("get_processing_providers", instance=instance)


@mcp.tool(
    title="Execute Processing Batch",
    description="Run one algorithm once per parameter dict in 'parameters_list'. "
    "Returns a per-run result with index and success/error status. Use for applying "
    "the same operation over many inputs in a single round-trip. timeout: seconds for the "
    "whole batch (default 55); runs that would start after it has elapsed come back as "
    "'skipped' with the completed ones intact, so raise it or split the list for big batches. "
    "ellipsoid: measurement ellipsoid for every run (e.g. 'EPSG:7030'); default is the project's.",
)
async def execute_processing_batch(
    ctx: Context,
    algorithm: str,
    parameters_list: list[dict],
    timeout: int | None = None,
    ellipsoid: str | None = None,
    instance: str | None = None,
) -> dict:
    await ctx.info(f"Batch processing {algorithm}: {len(parameters_list)} run(s)")
    params: dict[str, Any] = {"algorithm": algorithm, "parameters_list": parameters_list}
    if ellipsoid is not None:
        params["ellipsoid"] = ellipsoid
    if timeout is None:
        socket_timeout = TIMEOUT_LONG
    else:
        params["timeout"] = timeout
        socket_timeout = int(timeout) + 5
    return await _send(
        "execute_processing_batch", params, timeout=socket_timeout, instance=instance
    )


# --- Raster compute ---


@mcp.tool(
    title="Raster Calculator",
    description="Band math via the QGIS raster calculator. Reference loaded raster layers "
    "in the expression as 'LayerName@band' (e.g. '(\"dem@1\" > 1000) * 1'). Writes a GeoTIFF "
    "to output_path. Output grid, extent and CRS taken from reference_layer (layer id or "
    "name), defaulting to the first loaded file-based raster.",
)
async def raster_calculator(
    ctx: Context,
    expression: str,
    output_path: str,
    reference_layer: str | None = None,
    instance: str | None = None,
) -> dict:
    await ctx.info("Computing raster expression...")
    return await _send(
        "raster_calculator",
        {"expression": expression, "output_path": output_path, "reference_layer": reference_layer},
        timeout=TIMEOUT_LONG,
        instance=instance,
    )


@mcp.tool(
    title="Zonal Statistics",
    description="Per-polygon stats from a raster (native:zonalstatisticsfb). "
    "stats int codes: 0=count 1=sum 2=mean 3=median 4=stdev 5=min 6=max "
    "7=range 8=minority 9=majority 10=variety 11=variance (default [0,1,2]). New columns "
    "prefixed by 'prefix'. No output_path = in-memory layer.",
)
async def zonal_statistics(
    ctx: Context,
    polygon_layer: str,
    raster_layer: str,
    band: int = 1,
    prefix: str = "_",
    stats: list[int] | None = None,
    output_path: str | None = None,
    instance: str | None = None,
) -> dict:
    await ctx.info("Computing zonal statistics...")
    return await _send(
        "zonal_statistics",
        {
            "polygon_layer": polygon_layer,
            "raster_layer": raster_layer,
            "band": band,
            "prefix": prefix,
            "stats": stats,
            "output_path": output_path,
        },
        timeout=TIMEOUT_LONG,
        instance=instance,
    )


@mcp.tool(
    title="Sample Raster Values",
    annotations=ToolAnnotations(readOnlyHint=True),
    description="Sample raster pixel values at points. 'points' is a list of [x, y] in crs "
    "when given (reprojected to the raster), else in the raster's CRS. Omit 'band' to sample "
    "all bands. A null value is nodata when outside_extent is false; outside_extent true "
    "means the point is off the raster (often a CRS mix-up); transform_failed marks a point "
    "the raster's CRS cannot express.",
)
async def sample_raster_values(
    ctx: Context,
    raster_layer: str,
    points: list[list[float]],
    band: int | None = None,
    crs: str | None = None,
    instance: str | None = None,
) -> dict[str, Any]:
    params: dict[str, Any] = {"raster_layer": raster_layer, "points": points, "band": band}
    if crs:
        params["crs"] = crs
    return await _send("sample_raster_values", params, instance=instance)


# --- Export ---


@mcp.tool(
    title="Export Layer",
    annotations=ToolAnnotations(idempotentHint=True),
    description="Export vector/raster to disk; format from output_path extension "
    "(.gpkg, .shp, .geojson, .tif, ...). target_crs (e.g. 'EPSG:4326') reprojects on export. "
    "filter_expression (vector only) exports a subset matching a QGIS expression.",
)
async def export_layer(
    ctx: Context,
    layer_id: str,
    output_path: str,
    target_crs: str | None = None,
    filter_expression: str | None = None,
    instance: str | None = None,
) -> dict:
    await ctx.info(f"Exporting layer to {output_path}")
    return await _send(
        "export_layer",
        {
            "layer_id": layer_id,
            "output_path": output_path,
            "target_crs": target_crs,
            "filter_expression": filter_expression,
        },
        timeout=TIMEOUT_LONG,
        instance=instance,
    )


# --- Vector analysis ---


@mcp.tool(
    title="Field Calculator",
    description="Add (if missing) + populate a field from a QGIS expression, per feature, in-place. "
    "field_type: string|int|double|bool|date|datetime (default double). "
    "Example: expression='$area', field_name='area'. $area/$length use the project's "
    "ellipsoid and units (reported back as 'measurement'), not necessarily m2/m; the "
    "area()/length() functions are planimetric in the layer CRS (measurement.planimetric_units, "
    "squared for area()); length() of a string counts characters and reports no units. "
    "Returns updated and failed counts; failed features keep their old value and "
    "first_error says why. Refused while the layer has an open edit session.",
)
async def field_calculator(
    ctx: Context,
    layer_id: str,
    field_name: str,
    expression: str,
    field_type: str = "double",
    length: int = 0,
    precision: int = 0,
    instance: str | None = None,
) -> dict:
    return await _send(
        "field_calculator",
        {
            "layer_id": layer_id,
            "field_name": field_name,
            "expression": expression,
            "field_type": field_type,
            "length": length,
            "precision": precision,
        },
        instance=instance,
    )


@mcp.tool(
    title="Get Unique Values",
    annotations=ToolAnnotations(readOnlyHint=True),
    description="Return the distinct values of a field. Use 'limit' to cap results "
    "(default 1000, -1 for all). Useful before building categorized symbology or filters.",
)
async def get_unique_values(
    ctx: Context,
    layer_id: str,
    field: str,
    limit: int | None = None,
    instance: str | None = None,
) -> dict[str, Any]:
    return await _send(
        "get_unique_values",
        with_optional({"layer_id": layer_id, "field": field}, limit=limit),
        instance=instance,
    )


@mcp.tool(
    title="Spatial Join",
    description="Join attributes by location (native:joinattributesbylocation). "
    "predicates int list: 0=intersects 1=contains 2=equals 3=touches 4=overlaps "
    "5=within 6=crosses (default [0]). method: 0=one-to-many 1=first match (default) "
    "2=largest overlap. First match keeps one arbitrary match per target feature and drops "
    "the others; use 0 when several can match. join_fields = copied columns (default all). "
    "No output_path = in-memory layer. Returns joined_count (target features that found a "
    "match, whatever the method) next to target_features. warnings/warning_count report "
    "features QGIS skipped, e.g. invalid geometries under the Processing setting that skips "
    "them; fix them first (native:fixgeometries) or those features never match.",
)
async def spatial_join(
    ctx: Context,
    target_layer: str,
    join_layer: str,
    predicates: list[int] | None = None,
    join_fields: list[str] | None = None,
    method: int = 1,
    prefix: str = "",
    output_path: str | None = None,
    instance: str | None = None,
) -> dict:
    await ctx.info("Joining attributes by location...")
    return await _send(
        "spatial_join",
        {
            "target_layer": target_layer,
            "join_layer": join_layer,
            "predicates": predicates,
            "join_fields": join_fields,
            "method": method,
            "prefix": prefix,
            "output_path": output_path,
        },
        timeout=TIMEOUT_LONG,
        instance=instance,
    )


# --- Rendering ---


@mcp.tool(
    title="Render Map",
    annotations=ToolAnnotations(idempotentHint=True),
    description="Render the current map canvas to an image. Returns the image inline so you can see it. "
    "width and height are in pixels (default 800 x 600, at most 8192 a side). Optionally saves to "
    "a file path on disk.",
)
async def render_map(
    ctx: Context,
    width: int | None = None,
    height: int | None = None,
    path: str | None = None,
    instance: str | None = None,
) -> list:
    await ctx.info("Rendering map...")
    await ctx.report_progress(0, 100)
    params = with_optional({}, width=width, height=height)
    if path:
        params["path"] = path
    result = await _send("render_map_base64", params, timeout=TIMEOUT_LONG, instance=instance)
    await ctx.report_progress(100, 100)

    # The size the plugin rendered, which a read cap may have set.
    return make_render_response(result, result.get("width"), result.get("height"), path)


# --- Code Execution ---


@mcp.tool(
    title="Execute Code",
    annotations=ToolAnnotations(destructiveHint=True),
    description="Execute arbitrary PyQGIS code. Use for operations not covered by other tools. "
    "Has access to QgsProject, iface, and core QGIS classes. Returns stdout/stderr and elapsed "
    "seconds. timeout: seconds before the script is cancelled (default 55); a script that runs "
    "past it comes back with timed_out=True and the output printed so far, and its side effects "
    "stand. Raise timeout or split bulk work into several calls; QGIS is unresponsive while a "
    "script runs. A single blocking call (time.sleep, GDAL) cannot be interrupted before it returns. "
    "A script that raises or times out is a tool error carrying the traceback and output so far.",
)
async def execute_code(
    ctx: Context, code: str, timeout: int | None = None, instance: str | None = None
) -> dict:
    if not await _confirm_destructive(
        ctx, "Execute arbitrary PyQGIS code? This can modify your project and system."
    ):
        return {"ok": False, "message": "Cancelled by user"}
    await ctx.info("Executing PyQGIS code...")
    await ctx.report_progress(0, 100)
    params: dict[str, Any] = {"code": code}
    # Same ordering as execute_processing: the plugin's deadline comes first so
    # the caller gets a message and the partial output instead of a client
    # timeout while QGIS keeps running the script (#43).
    if timeout is None:
        socket_timeout = TIMEOUT_LONG
    else:
        params["timeout"] = timeout
        socket_timeout = int(timeout) + 5
    result = await _send("execute_code", params, timeout=socket_timeout, instance=instance)
    await ctx.report_progress(100, 100)
    if failure := code_failure_message(result):
        raise ToolError(failure)
    return result


# --- High-Value Capabilities ---


@mcp.tool(
    title="Get Active Layer",
    annotations=ToolAnnotations(readOnlyHint=True),
    description="Get the currently active (selected) layer in the QGIS layer panel.",
    structured_output=True,
)
async def get_active_layer(ctx: Context, instance: str | None = None) -> dict[str, Any]:
    return await _send("get_active_layer", instance=instance)


@mcp.tool(
    title="Set Active Layer",
    annotations=ToolAnnotations(idempotentHint=True),
    description="Set the active layer in the QGIS layer panel by layer ID.",
)
async def set_active_layer(ctx: Context, layer_id: str, instance: str | None = None) -> dict:
    return await _send("set_active_layer", {"layer_id": layer_id}, instance=instance)


@mcp.tool(
    title="Get Canvas Scale",
    annotations=ToolAnnotations(readOnlyHint=True),
    description="Get the current map canvas scale, rotation, and magnification factor.",
    structured_output=True,
)
async def get_canvas_scale(ctx: Context, instance: str | None = None) -> dict[str, Any]:
    return await _send("get_canvas_scale", instance=instance)


@mcp.tool(
    title="Set Canvas Scale",
    annotations=ToolAnnotations(idempotentHint=True),
    description="Set the map canvas scale and/or rotation. Provide scale as denominator "
    "(e.g. 50000 for 1:50000). Rotation in degrees (0-360).",
)
async def set_canvas_scale(
    ctx: Context,
    scale: float | None = None,
    rotation: float | None = None,
    instance: str | None = None,
) -> dict:
    params: dict[str, Any] = {}
    if scale is not None:
        params["scale"] = scale
    if rotation is not None:
        params["rotation"] = rotation
    return await _send("set_canvas_scale", params, instance=instance)


@mcp.tool(
    title="Get Layer Labeling",
    annotations=ToolAnnotations(readOnlyHint=True),
    description="Get the labeling configuration of a vector layer: enabled state, field, font size, color.",
    structured_output=True,
)
async def get_layer_labeling(
    ctx: Context,
    layer_id: str,
    instance: str | None = None,
) -> dict[str, Any]:
    return await _send("get_layer_labeling", {"layer_id": layer_id}, instance=instance)


@mcp.tool(
    title="Set Layer Labeling",
    description="Configure labeling for a vector layer. Set enabled=false to disable labels. "
    "Set field_name to the attribute field to label with. Optional: font_size (float), "
    "color (hex like '#000000').",
)
async def set_layer_labeling(
    ctx: Context,
    layer_id: str,
    enabled: bool = True,
    field_name: str | None = None,
    font_size: float | None = None,
    color: str | None = None,
    instance: str | None = None,
) -> dict:
    params: dict[str, Any] = {"layer_id": layer_id, "enabled": enabled}
    if field_name is not None:
        params["field_name"] = field_name
    if font_size is not None:
        params["font_size"] = font_size
    if color is not None:
        params["color"] = color
    return await _send("set_layer_labeling", params, instance=instance)


@mcp.tool(
    title="Get Label Diagnostics",
    annotations=ToolAnnotations(readOnlyHint=True),
    description="Report labels QGIS placed and labels it dropped due to collisions or obstacles, "
    "without modifying the project or exporting anything. Inspects either the map canvas "
    "(layout_name=None) or a print layout's map item (layout_name set, optional map_item_id "
    "defaulting to the largest map item). Layout mode defaults dpi to the layout's export "
    "resolution (typically 300); canvas mode keeps the live canvas DPI unless dpi or "
    "width+height (e.g. matching render_map at 96 dpi) are passed. Optional layer_ids filters "
    "the reported layers while keeping all other layers in the render so cross-layer collisions "
    "and obstacles remain accurate. Set include_placed=true to also return placed labels "
    "(both lists capped by limit, default 100).",
    structured_output=True,
)
async def get_label_diagnostics(
    ctx: Context,
    layout_name: str | None = None,
    map_item_id: str | None = None,
    dpi: float | None = None,
    width: int | None = None,
    height: int | None = None,
    layer_ids: list[str] | None = None,
    include_placed: bool = False,
    limit: int = 100,
    instance: str | None = None,
) -> dict[str, Any]:
    target = f"layout '{layout_name}'" if layout_name else "canvas"
    await ctx.info(f"Running label diagnostics on {target}...")
    params: dict[str, Any] = {
        "include_placed": include_placed,
        "limit": limit,
    }
    if layout_name is not None:
        params["layout_name"] = layout_name
    if map_item_id is not None:
        params["map_item_id"] = map_item_id
    if dpi is not None:
        params["dpi"] = dpi
    if width is not None:
        params["width"] = width
    if height is not None:
        params["height"] = height
    if layer_ids is not None:
        params["layer_ids"] = layer_ids
    return await _send("get_label_diagnostics", params, timeout=TIMEOUT_LONG, instance=instance)


@mcp.tool(
    title="Get Layer CRS",
    annotations=ToolAnnotations(readOnlyHint=True),
    description="Get the coordinate reference system (CRS) of a layer: EPSG code, description, "
    "whether geographic, and PROJ4 string.",
    structured_output=True,
)
async def get_layer_crs(ctx: Context, layer_id: str, instance: str | None = None) -> dict[str, Any]:
    return await _send("get_layer_crs", {"layer_id": layer_id}, instance=instance)


@mcp.tool(
    title="Set Layer CRS",
    description="Set the CRS of a layer (e.g. 'EPSG:4326'). This does NOT reproject data - "
    "it only changes how the layer's coordinates are interpreted.",
)
async def set_layer_crs(ctx: Context, layer_id: str, crs: str, instance: str | None = None) -> dict:
    return await _send("set_layer_crs", {"layer_id": layer_id, "crs": crs}, instance=instance)


@mcp.tool(
    title="Get Bookmarks",
    annotations=ToolAnnotations(readOnlyHint=True),
    description="Get spatial bookmarks from the project. Each bookmark has a name, group, "
    "extent (xmin/ymin/xmax/ymax), and CRS.",
    structured_output=True,
)
async def get_bookmarks(ctx: Context, instance: str | None = None) -> dict[str, Any]:
    return await _send("get_bookmarks", instance=instance)


@mcp.tool(
    title="Add Bookmark",
    description="Add a spatial bookmark to the project for quick navigation. "
    "Provide a name and extent (xmin/ymin/xmax/ymax), in crs when given, else the project "
    "CRS.",
)
async def add_bookmark(
    ctx: Context,
    name: str,
    xmin: float,
    ymin: float,
    xmax: float,
    ymax: float,
    crs: str | None = None,
    group: str = "",
    instance: str | None = None,
) -> dict:
    params: dict[str, Any] = {
        "name": name,
        "xmin": xmin,
        "ymin": ymin,
        "xmax": xmax,
        "ymax": ymax,
        "group": group,
    }
    if crs:
        params["crs"] = crs
    return await _send("add_bookmark", params, instance=instance)


@mcp.tool(
    title="Remove Bookmark",
    annotations=ToolAnnotations(destructiveHint=True),
    description="Remove a spatial bookmark by its ID.",
)
async def remove_bookmark(ctx: Context, bookmark_id: str, instance: str | None = None) -> dict:
    return await _send("remove_bookmark", {"bookmark_id": bookmark_id}, instance=instance)


@mcp.tool(
    title="Get Map Themes",
    annotations=ToolAnnotations(readOnlyHint=True),
    description="Get map themes (visibility presets). Each theme stores which layers are visible.",
    structured_output=True,
)
async def get_map_themes(ctx: Context, instance: str | None = None) -> dict[str, Any]:
    return await _send("get_map_themes", instance=instance)


@mcp.tool(
    title="Add Map Theme",
    description="Create a map theme from the current layer visibility state. "
    "If a theme with this name exists, it will be updated.",
)
async def add_map_theme(ctx: Context, name: str, instance: str | None = None) -> dict:
    return await _send("add_map_theme", {"name": name}, instance=instance)


@mcp.tool(
    title="Remove Map Theme",
    annotations=ToolAnnotations(destructiveHint=True),
    description="Remove a map theme by name.",
)
async def remove_map_theme(ctx: Context, name: str, instance: str | None = None) -> dict:
    return await _send("remove_map_theme", {"name": name}, instance=instance)


@mcp.tool(
    title="Apply Map Theme",
    annotations=ToolAnnotations(idempotentHint=True),
    description="Apply a map theme - restores the layer visibility state saved in the theme.",
)
async def apply_map_theme(ctx: Context, name: str, instance: str | None = None) -> dict:
    return await _send("apply_map_theme", {"name": name}, instance=instance)


@mcp.tool(
    title="Set Project CRS",
    description="Set the project coordinate reference system (e.g. 'EPSG:4326', 'EPSG:3857'). "
    "This changes how layers are projected on the map canvas.",
)
async def set_project_crs(ctx: Context, crs: str, instance: str | None = None) -> list:
    result = await _send("set_project_crs", {"crs": crs}, instance=instance)
    return make_project_response(result)


# --- Batch ---


@mcp.tool(
    title="Batch Commands",
    description="Execute multiple commands in a single round-trip. Each command is "
    '{"type": "<command_name>", "params": {...}}. Destructive commands '
    f"({', '.join(sorted(BATCH_BLOCKED_COMMANDS))}) "
    "are not allowed in batch, call them individually.",
)
async def batch_commands(
    ctx: Context, commands: list[dict], instance: str | None = None
) -> list[dict[str, Any]]:
    error = batch_entry_error(commands)
    if error:
        raise ToolError(error)
    return await _send(
        "batch", {"commands": commands}, timeout=batch_timeout(commands), instance=instance
    )


# --- Print Layouts ---


@mcp.tool(
    title="List Layouts",
    annotations=ToolAnnotations(readOnlyHint=True),
    description="List all print layouts in the current project with names and page counts.",
    structured_output=True,
)
async def list_layouts(ctx: Context, instance: str | None = None) -> dict[str, Any]:
    return await _send("list_layouts", instance=instance)


@mcp.tool(
    title="Export Layout",
    annotations=ToolAnnotations(idempotentHint=True),
    description="Export a print layout to file. format: 'pdf', 'png', 'jpg', 'svg'. "
    "dpi: resolution (default 300).",
)
async def export_layout(
    ctx: Context,
    layout_name: str,
    path: str,
    format: str = "pdf",
    dpi: int = 300,
    instance: str | None = None,
) -> dict:
    return await _send(
        "export_layout",
        {
            "layout_name": layout_name,
            "path": path,
            "format": format,
            "dpi": dpi,
        },
        instance=instance,
    )


# --- Message Log & Debugging ---


@mcp.tool(
    title="Get Message Log",
    annotations=ToolAnnotations(readOnlyHint=True),
    description="Get QGIS message log entries. Filter by level ('info', 'warning', 'critical', "
    "'success', 'none') "
    "and/or tag (e.g. 'QGIS MCP'). Returns newest first.",
    structured_output=True,
)
async def get_message_log(
    ctx: Context,
    level: str | None = None,
    tag: str | None = None,
    limit: int = 100,
    instance: str | None = None,
) -> dict[str, Any]:
    params = {"limit": limit}
    if level:
        params["level"] = level
    if tag:
        params["tag"] = tag
    return await _send("get_message_log", params, instance=instance)


# --- Plugin Management ---


@mcp.tool(
    title="List Plugins",
    annotations=ToolAnnotations(readOnlyHint=True),
    description="List installed QGIS plugins with name, enabled status, and version. "
    "Set enabled_only=true to list only active plugins.",
    structured_output=True,
)
async def list_plugins(
    ctx: Context,
    enabled_only: bool = False,
    instance: str | None = None,
) -> dict[str, Any]:
    return await _send("list_plugins", {"enabled_only": enabled_only}, instance=instance)


@mcp.tool(
    title="Get Plugin Info",
    annotations=ToolAnnotations(readOnlyHint=True),
    description="Get detailed info for a specific plugin: name, enabled, version, description, author, path.",
    structured_output=True,
)
async def get_plugin_info(
    ctx: Context,
    plugin_name: str,
    instance: str | None = None,
) -> dict[str, Any]:
    return await _send("get_plugin_info", {"plugin_name": plugin_name}, instance=instance)


@mcp.tool(
    title="Reload Plugin",
    annotations=ToolAnnotations(destructiveHint=True),
    description="Reload a QGIS plugin by name. Cannot reload the MCP plugin itself. "
    "Useful during plugin development.",
)
async def reload_plugin(ctx: Context, plugin_name: str, instance: str | None = None) -> dict:
    await ctx.info(f"Reloading plugin: {plugin_name}")
    return await _send("reload_plugin", {"plugin_name": plugin_name}, instance=instance)


# --- Layer Tree ---


@mcp.tool(
    title="Get Layer Tree",
    annotations=ToolAnnotations(readOnlyHint=True),
    description="Get the full layer tree structure with groups and layers. "
    "Returns recursive tree with type, name, visibility, and children.",
    structured_output=True,
)
async def get_layer_tree(ctx: Context, instance: str | None = None) -> dict[str, Any]:
    return await _send("get_layer_tree", instance=instance)


@mcp.tool(
    title="Create Layer Group",
    description="Create a new layer group in the layer tree. "
    "Optionally specify a parent group name.",
)
async def create_layer_group(
    ctx: Context,
    name: str,
    parent: str | None = None,
    instance: str | None = None,
) -> dict:
    params = {"name": name}
    if parent:
        params["parent"] = parent
    return await _send("create_layer_group", params, instance=instance)


@mcp.tool(title="Move Layer to Group", description="Move a layer into a layer group by group name.")
async def move_layer_to_group(
    ctx: Context,
    layer_id: str,
    group_name: str,
    instance: str | None = None,
) -> dict:
    return await _send(
        "move_layer_to_group", {"layer_id": layer_id, "group_name": group_name}, instance=instance
    )


# --- Layer Properties ---


@mcp.tool(
    title="Set Layer Property",
    annotations=ToolAnnotations(idempotentHint=True),
    description="Set a layer property. Supported properties: opacity (0.0-1.0), name (string), "
    "min_scale, max_scale (float), scale_visibility (bool).",
)
async def set_layer_property(
    ctx: Context,
    layer_id: str,
    property: str,
    value: str,
    instance: str | None = None,
) -> dict:
    return await _send(
        "set_layer_property",
        {"layer_id": layer_id, "property": property, "value": value},
        instance=instance,
    )


@mcp.tool(
    title="Get Layer Extent",
    annotations=ToolAnnotations(readOnlyHint=True),
    description="Get the spatial extent (bounding box) and CRS of a layer.",
    structured_output=True,
)
async def get_layer_extent(
    ctx: Context,
    layer_id: str,
    instance: str | None = None,
) -> dict[str, Any]:
    return await _send("get_layer_extent", {"layer_id": layer_id}, instance=instance)


# --- Project Variables ---


@mcp.tool(
    title="Get Project Variables",
    annotations=ToolAnnotations(readOnlyHint=True),
    description="Get all project-level variables (key-value pairs set in Project Properties).",
    structured_output=True,
)
async def get_project_variables(ctx: Context, instance: str | None = None) -> dict[str, Any]:
    return await _send("get_project_variables", instance=instance)


@mcp.tool(
    title="Set Project Variable",
    annotations=ToolAnnotations(idempotentHint=True),
    description="Set a project-level variable. Variables are accessible in expressions as @key.",
)
async def set_project_variable(
    ctx: Context,
    key: str,
    value: str,
    instance: str | None = None,
) -> dict:
    return await _send("set_project_variable", {"key": key, "value": value}, instance=instance)


# --- Expression Validation ---


@mcp.tool(
    title="Validate Expression",
    annotations=ToolAnnotations(readOnlyHint=True),
    description="Validate a QGIS expression. Returns whether it's valid, any parse errors, "
    "and referenced column names. Optionally test against a layer's fields.",
    structured_output=True,
)
async def validate_expression(
    ctx: Context,
    expression: str,
    layer_id: str | None = None,
    instance: str | None = None,
) -> dict[str, Any]:
    params = {"expression": expression}
    if layer_id:
        params["layer_id"] = layer_id
    return await _send("validate_expression", params, instance=instance)


# --- Settings ---


@mcp.tool(
    title="Get Setting",
    annotations=ToolAnnotations(readOnlyHint=True),
    description=(
        "Read a QGIS setting by key path (e.g. 'qgis/sketching/sketching_enabled'). "
        "Keys naming a credential (password, secret, token, API key) are refused."
    ),
    structured_output=True,
)
async def get_setting(ctx: Context, key: str, instance: str | None = None) -> dict[str, Any]:
    return await _send("get_setting", {"key": key}, instance=instance)


@mcp.tool(
    title="Set Setting",
    annotations=ToolAnnotations(destructiveHint=True),
    description="Write a QGIS setting. Use with care - incorrect settings can affect QGIS behavior.",
)
async def set_setting(ctx: Context, key: str, value: str, instance: str | None = None) -> dict:
    if not await _confirm_destructive(
        ctx, f"Set QGIS setting '{key}'? Incorrect settings can affect behavior."
    ):
        return {"ok": False, "message": "Cancelled by user"}
    return await _send("set_setting", {"key": key, "value": value}, instance=instance)


# --- CRS Transformation ---


@mcp.tool(
    title="Transform Coordinates",
    annotations=ToolAnnotations(readOnlyHint=True),
    description="Transform coordinates between CRS. Accepts a point {x, y}, "
    "a point list [{x, y}, ...], or a bbox {xmin, ymin, xmax, ymax}. "
    "Returns the same format. x is always longitude/easting and y latitude/northing, "
    "including for EPSG:4326. A bbox that crosses the antimeridian comes back with "
    "xmin > xmax and crosses_antimeridian: true.",
    structured_output=True,
)
async def transform_coordinates(
    ctx: Context,
    source_crs: str,
    target_crs: str,
    point: dict | None = None,
    points: list[dict] | None = None,
    bbox: dict | None = None,
    instance: str | None = None,
) -> dict[str, Any]:
    params = {"source_crs": source_crs, "target_crs": target_crs}
    if point:
        params["point"] = point
    if points:
        params["points"] = points
    if bbox:
        params["bbox"] = bbox
    return await _send("transform_coordinates", params, instance=instance)


# --- Data Source Connections ---


@mcp.tool(
    title="List Connections",
    annotations=ToolAnnotations(readOnlyHint=True),
    description="List the data source connections saved in QGIS (PostgreSQL, GeoPackage, SpatiaLite, "
    "MS SQL, Oracle, ...) - the Browser panel entries. Optionally filter by provider "
    "(e.g. 'postgres', 'ogr', 'spatialite'). Passwords are redacted from the URIs.",
    structured_output=True,
)
async def list_connections(
    ctx: Context, provider: str | None = None, instance: str | None = None
) -> dict[str, Any]:
    return await _send("list_connections", {"provider": provider}, instance=instance)


@mcp.tool(
    title="Create PostgreSQL Connection",
    description="Validate and save a new PostgreSQL Browser-panel connection. Passwords are never "
    "accepted: credentials come from a QGIS Authentication Manager configuration, from the libpq "
    "service file (pg_service.conf), or both. connection_mode selects which parameters are "
    "required; when the user's intent is unclear, ask which mode applies before calling. "
    "endpoint_using_auth_manager: host, port, database, auth_config_id (port must be the actual "
    "database port supplied by the caller or user, this tool never assumes 5432). "
    "service_using_auth_manager: service (the name defined in pg_service.conf) and auth_config_id; "
    "database optionally overrides the service file's dbname. service_only: service; database "
    "optionally overrides dbname; do not pass auth_config_id. Parameters a mode does not use are "
    "rejected. Fails if name already exists or the database cannot be reached. ssl_mode is one of "
    "prefer (default), disable, allow, require, verify-ca, or verify-full.",
    structured_output=True,
)
async def create_postgresql_connection(
    ctx: Context,
    name: str,
    connection_mode: Literal[
        "endpoint_using_auth_manager", "service_using_auth_manager", "service_only"
    ],
    host: str | None = None,
    port: int | None = None,
    database: str | None = None,
    auth_config_id: str | None = None,
    ssl_mode: str = "prefer",
    service: str | None = None,
    instance: str | None = None,
) -> dict[str, Any]:
    return await _send(
        "create_postgresql_connection",
        {
            "name": name,
            "connection_mode": connection_mode,
            "host": host,
            "port": port,
            "database": database,
            "auth_config_id": auth_config_id,
            "ssl_mode": ssl_mode,
            "service": service,
        },
        timeout=TIMEOUT_LONG,
        instance=instance,
    )


@mcp.tool(
    title="List Connection Tables",
    annotations=ToolAnnotations(readOnlyHint=True),
    description="List tables reachable through a saved connection. On providers with schemas "
    "(PostgreSQL), omit schema to get the schema list first, then pass one. Returns each table's "
    "geometry column, CRS, primary key and kind.",
    structured_output=True,
)
async def list_connection_tables(
    ctx: Context,
    provider: str,
    connection: str,
    schema: str | None = None,
    instance: str | None = None,
) -> dict[str, Any]:
    return await _send(
        "list_connection_tables",
        {"provider": provider, "connection": connection, "schema": schema},
        instance=instance,
    )


@mcp.tool(
    title="Add Layer from Connection",
    description="Load a table from a saved connection as a project layer. Pass table (+ schema), "
    "or sql to build a query layer executed by the database. For a SQL layer, geometry_column "
    "and primary_key may be needed for QGIS to map/identify the result.",
)
async def add_layer_from_connection(
    ctx: Context,
    provider: str,
    connection: str,
    table: str | None = None,
    schema: str | None = None,
    sql: str | None = None,
    geometry_column: str | None = None,
    primary_key: str | None = None,
    name: str | None = None,
    instance: str | None = None,
) -> list:
    result = await _send(
        "add_layer_from_connection",
        {
            "provider": provider,
            "connection": connection,
            "table": table,
            "schema": schema,
            "sql": sql,
            "geometry_column": geometry_column,
            "primary_key": primary_key,
            "name": name,
        },
        timeout=TIMEOUT_LONG,
        instance=instance,
    )
    return make_layer_response(result)


@mcp.tool(
    title="Import Layer to Connection",
    annotations=ToolAnnotations(destructiveHint=True),
    description="Write a loaded vector layer into a saved connection as a new table "
    "(PostgreSQL, GeoPackage, ...). Fails if the table exists unless overwrite=true.",
)
async def import_layer_to_connection(
    ctx: Context,
    layer_id: str,
    provider: str,
    connection: str,
    table: str,
    schema: str | None = None,
    overwrite: bool = False,
    instance: str | None = None,
) -> dict:
    if overwrite and not await _confirm_destructive(
        ctx, f"Overwrite table '{table}' in connection '{connection}'? This cannot be undone."
    ):
        return {"ok": False, "message": "Cancelled by user"}
    await ctx.info(f"Importing layer {layer_id} into {connection}.{table}")
    return await _send(
        "import_layer_to_connection",
        {
            "layer_id": layer_id,
            "provider": provider,
            "connection": connection,
            "table": table,
            "schema": schema,
            "overwrite": overwrite,
        },
        timeout=TIMEOUT_LONG,
        instance=instance,
    )


@mcp.tool(
    title="Execute Connection SQL",
    annotations=ToolAnnotations(destructiveHint=True),
    description="Run SQL directly on the database behind a saved connection (server-side, not a "
    "virtual layer - use execute_sql for that). Can modify the database: DDL/DML run as issued. "
    "limit caps returned rows (default 100, -1 for all).",
)
async def execute_connection_sql(
    ctx: Context,
    provider: str,
    connection: str,
    sql: str,
    limit: int | None = None,
    instance: str | None = None,
) -> dict[str, Any]:
    if not await _confirm_destructive(ctx, f"Run SQL on connection '{connection}'?\n\n{sql}"):
        return {"ok": False, "message": "Cancelled by user"}
    return await _send(
        "execute_connection_sql",
        with_optional({"provider": provider, "connection": connection, "sql": sql}, limit=limit),
        timeout=TIMEOUT_LONG,
        instance=instance,
    )


@mcp.tool(
    title="Add Web Layer",
    description="Add a web layer (XYZ, WMS, WFS) to the project. service: 'xyz', 'wms', 'wfs'. "
    "crs is optional and only meaningful for wms ('crs=' in the uri) and wfs ('srsname='): "
    "leave it unset to take whatever the service serves natively. XYZ tiles are always "
    "EPSG:3857, so requesting another CRS for them is an error rather than a silent no-op. "
    "The response reports the CRS the layer actually got.",
)
async def add_web_layer(
    ctx: Context,
    url: str,
    service: str,
    name: str | None = None,
    crs: str | None = None,
    instance: str | None = None,
) -> list:
    params = {"url": url, "service": service}
    if crs:
        params["crs"] = crs
    if name:
        params["name"] = name
    result = await _send("add_web_layer", params, instance=instance)
    return make_layer_response(result)


@mcp.tool(
    title="Add Table Join",
    description="Add a table join to a vector layer.",
)
async def add_table_join(
    ctx: Context,
    target_layer_id: str,
    join_layer_id: str,
    target_field: str,
    join_field: str,
    prefix: str = "",
    instance: str | None = None,
) -> dict:
    params = {
        "target_layer_id": target_layer_id,
        "join_layer_id": join_layer_id,
        "target_field": target_field,
        "join_field": join_field,
        "prefix": prefix,
    }
    return await _send("add_table_join", params, instance=instance)


@mcp.tool(
    title="Add Field",
    description="Add a new field to a vector layer. field_type: 'string', 'int', 'double', "
    "'bool', 'date', 'datetime'. Inside an edit session the change is buffered (undoable, "
    "discarded by rollback); otherwise it is written straight to the data source.",
)
async def add_field(
    ctx: Context,
    layer_id: str,
    field_name: str,
    field_type: str,
    length: int | None = None,
    precision: int | None = None,
    instance: str | None = None,
) -> dict:
    params = {
        "layer_id": layer_id,
        "field_name": field_name,
        "field_type": field_type,
    }
    if length is not None:
        params["length"] = length
    if precision is not None:
        params["precision"] = precision
    return await _send("add_field", params, instance=instance)


@mcp.tool(
    title="Delete Field",
    annotations=ToolAnnotations(destructiveHint=True),
    description="Delete a field from a vector layer. Inside an edit session the change is "
    "buffered (undoable, discarded by rollback).",
)
async def delete_field(
    ctx: Context,
    layer_id: str,
    field_name: str,
    instance: str | None = None,
) -> dict:
    if not await _confirm_destructive(ctx, f"Delete field '{field_name}' from layer {layer_id}?"):
        return {"ok": False, "message": "Cancelled by user"}
    return await _send(
        "delete_field", {"layer_id": layer_id, "field_name": field_name}, instance=instance
    )


@mcp.tool(
    title="Rename Field",
    description="Rename a field in a vector layer. Inside an edit session the change is "
    "buffered (undoable, discarded by rollback).",
)
async def rename_field(
    ctx: Context,
    layer_id: str,
    old_name: str,
    new_name: str,
    instance: str | None = None,
) -> dict:
    return await _send(
        "rename_field",
        {"layer_id": layer_id, "old_name": old_name, "new_name": new_name},
        instance=instance,
    )


@mcp.tool(
    title="Apply Style QML",
    description=(
        "Apply a QGIS QML style to a layer, from a file (path) or inline QML text (qml); pass "
        "exactly one. Use it for styles the other styling tools do not model (rule-based "
        "renderers, data-defined properties, SVG fills, blend modes). Rejected, with the "
        "previous style restored, if the XML is malformed, targets the other layer kind, or "
        "QGIS loads a different renderer than the QML declares. Tip: save_style_qml on a "
        "similar layer gives a template in this QGIS version's format."
    ),
)
async def apply_style_qml(
    ctx: Context,
    layer_id: str,
    path: str | None = None,
    qml: str | None = None,
    instance: str | None = None,
) -> dict:
    params = {"layer_id": layer_id}
    if path is not None:
        params["path"] = path
    if qml is not None:
        params["qml"] = qml
    return await _send("apply_style_qml", params, instance=instance)


@mcp.tool(
    title="Save Style QML",
    description="Save a layer's style to a QGIS QML file.",
)
async def save_style_qml(
    ctx: Context,
    layer_id: str,
    path: str,
    instance: str | None = None,
) -> dict:
    return await _send("save_style_qml", {"layer_id": layer_id, "path": path}, instance=instance)


@mcp.tool(
    title="Create Layout",
    description="Create a new print layout.",
)
async def create_layout(ctx: Context, name: str, instance: str | None = None) -> dict:
    return await _send("create_layout", {"name": name}, instance=instance)


@mcp.tool(
    title="Add Layout Map",
    description="Add a map item to a print layout at specified position and size (in millimeters).",
)
async def add_layout_map(
    ctx: Context,
    layout_name: str,
    x: float,
    y: float,
    width: float,
    height: float,
    instance: str | None = None,
) -> dict:
    return await _send(
        "add_layout_map",
        {"layout_name": layout_name, "x": x, "y": y, "width": width, "height": height},
        instance=instance,
    )


@mcp.tool(
    title="Get Layout Info",
    annotations=ToolAnnotations(readOnlyHint=True),
    description="List items in a print layout (type, id, uuid, position, size) and page count.",
    structured_output=True,
)
async def get_layout_info(
    ctx: Context,
    layout_name: str,
    instance: str | None = None,
) -> dict[str, Any]:
    return await _send("get_layout_info", {"layout_name": layout_name}, instance=instance)


@mcp.tool(
    title="Add Layout Label",
    description="Add a text label to a print layout (mm). text may contain [% expression %] "
    "for dynamic content. color is hex (e.g. '#000000').",
)
async def add_layout_label(
    ctx: Context,
    layout_name: str,
    text: str,
    x: float = 10,
    y: float = 10,
    width: float = 100,
    height: float = 20,
    font_size: int = 12,
    color: str = "#000000",
    instance: str | None = None,
) -> dict:
    return await _send(
        "add_layout_label",
        {
            "layout_name": layout_name,
            "text": text,
            "x": x,
            "y": y,
            "width": width,
            "height": height,
            "font_size": font_size,
            "color": color,
        },
        instance=instance,
    )


@mcp.tool(
    title="Add Layout Legend",
    description="Add a legend to a print layout, linked to a map item (defaults to the first "
    "map item). Position/size in mm.",
)
async def add_layout_legend(
    ctx: Context,
    layout_name: str,
    map_item_id: str | None = None,
    x: float = 10,
    y: float = 10,
    width: float = 80,
    height: float = 100,
    title: str = "Legend",
    instance: str | None = None,
) -> dict:
    return await _send(
        "add_layout_legend",
        {
            "layout_name": layout_name,
            "map_item_id": map_item_id,
            "x": x,
            "y": y,
            "width": width,
            "height": height,
            "title": title,
        },
        instance=instance,
    )


@mcp.tool(
    title="Add Layout Scale Bar",
    description="Add a scale bar to a print layout, linked to a map item. style e.g. "
    "'Single Box', 'Double Box', 'Line Ticks Up', 'Numeric'.",
)
async def add_layout_scalebar(
    ctx: Context,
    layout_name: str,
    map_item_id: str | None = None,
    x: float = 10,
    y: float = 180,
    width: float = 80,
    height: float = 20,
    style: str = "Single Box",
    instance: str | None = None,
) -> dict:
    return await _send(
        "add_layout_scalebar",
        {
            "layout_name": layout_name,
            "map_item_id": map_item_id,
            "x": x,
            "y": y,
            "width": width,
            "height": height,
            "style": style,
        },
        instance=instance,
    )


@mcp.tool(
    title="Add Layout Picture",
    description="Add a picture or SVG (logo, north arrow) to a print layout. path is an image "
    "or SVG file path. Position/size in mm.",
)
async def add_layout_picture(
    ctx: Context,
    layout_name: str,
    path: str,
    x: float = 10,
    y: float = 10,
    width: float = 30,
    height: float = 30,
    instance: str | None = None,
) -> dict:
    return await _send(
        "add_layout_picture",
        {
            "layout_name": layout_name,
            "path": path,
            "x": x,
            "y": y,
            "width": width,
            "height": height,
        },
        instance=instance,
    )


@mcp.tool(
    title="Add Layout Table",
    description="Add an attribute table for a vector layer to a print layout. "
    "max_rows caps the number of features shown. Position/size in mm.",
)
async def add_layout_table(
    ctx: Context,
    layout_name: str,
    layer_id: str,
    x: float = 10,
    y: float = 10,
    width: float = 180,
    height: float = 80,
    max_rows: int = 20,
    instance: str | None = None,
) -> dict:
    return await _send(
        "add_layout_table",
        {
            "layout_name": layout_name,
            "layer_id": layer_id,
            "x": x,
            "y": y,
            "width": width,
            "height": height,
            "max_rows": max_rows,
        },
        instance=instance,
    )


@mcp.tool(
    title="Configure Atlas",
    description="Configure a print layout's atlas: coverage_layer (vector layer id) drives one "
    "page per feature. Optional page_name_expression, filter_expression, sort_expression.",
)
async def configure_atlas(
    ctx: Context,
    layout_name: str,
    coverage_layer: str,
    enabled: bool = True,
    page_name_expression: str | None = None,
    filter_expression: str | None = None,
    sort_expression: str | None = None,
    instance: str | None = None,
) -> dict:
    return await _send(
        "configure_atlas",
        {
            "layout_name": layout_name,
            "coverage_layer": coverage_layer,
            "enabled": enabled,
            "page_name_expression": page_name_expression,
            "filter_expression": filter_expression,
            "sort_expression": sort_expression,
        },
        instance=instance,
    )


@mcp.tool(
    title="Export Atlas",
    annotations=ToolAnnotations(idempotentHint=True),
    description="Export a configured atlas. format 'pdf' writes a single multi-page file at "
    "output_path; image formats ('png','jpg','tif') write one file per feature into the "
    "output_path directory. Call configure_atlas first.",
)
async def export_atlas(
    ctx: Context,
    layout_name: str,
    output_path: str,
    format: str = "pdf",
    dpi: int = 300,
    instance: str | None = None,
) -> dict:
    await ctx.info(f"Exporting atlas '{layout_name}' as {format} to {output_path}")
    return await _send(
        "export_atlas",
        {
            "layout_name": layout_name,
            "output_path": output_path,
            "format": format,
            "dpi": dpi,
        },
        timeout=TIMEOUT_LONG,
        instance=instance,
    )


@mcp.tool(
    title="Remove Layout",
    annotations=ToolAnnotations(destructiveHint=True),
    description="Remove a print layout from the project.",
)
async def remove_layout(ctx: Context, layout_name: str, instance: str | None = None) -> dict:
    if not await _confirm_destructive(ctx, f"Remove layout '{layout_name}'?"):
        return {"ok": False, "message": "Cancelled by user"}
    return await _send("remove_layout", {"layout_name": layout_name}, instance=instance)


@mcp.tool(
    title="Execute SQL",
    description="SQL across loaded layers via a virtual layer; reference layers by name in "
    "FROM/JOIN. as_layer=True registers the result as a new layer (set geometry_field for "
    "spatial output); else returns rows inline, capped by limit (default 1000, negative for all) "
    "with a truncated flag. layers limits sources by layer id.",
)
async def execute_sql(
    ctx: Context,
    query: str,
    layers: list[str] | None = None,
    as_layer: bool = False,
    layer_name: str = "sql_result",
    geometry_field: str | None = None,
    uid_field: str | None = None,
    limit: int | None = None,
    instance: str | None = None,
) -> dict:
    return await _send(
        "execute_sql",
        with_optional(
            {
                "query": query,
                "layers": layers,
                "as_layer": as_layer,
                "layer_name": layer_name,
                "geometry_field": geometry_field,
                "uid_field": uid_field,
            },
            limit=limit,
        ),
        timeout=TIMEOUT_LONG,
        instance=instance,
    )


@mcp.tool(
    title="Evaluate Expression",
    annotations=ToolAnnotations(readOnlyHint=True),
    description="Evaluate a standalone QGIS expression to a scalar value (e.g. "
    "aggregate('layer','sum','field'), @project_var, now()). Optional layer_id adds layer "
    "scope. Distinct from validate_expression (validate only) and field_calculator (per-feature).",
)
async def evaluate_expression(
    ctx: Context,
    expression: str,
    layer_id: str | None = None,
    instance: str | None = None,
) -> dict:
    return await _send(
        "evaluate_expression",
        {"expression": expression, "layer_id": layer_id},
        instance=instance,
    )


@mcp.tool(
    title="Identify Features",
    annotations=ToolAnnotations(readOnlyHint=True),
    description="Identify features at a point [x, y] across layers (map-click analogue). "
    "The point and tolerance are in crs when given, else the project CRS; layers in another "
    "CRS are reprojected. tolerance (in those units) expands the search; 0 = exact hit. "
    "layer_ids limits the search (default: visible vector layers). limit caps features per "
    "layer (default 10). Layers the point cannot be transformed into are listed in skipped_layers.",
)
async def identify_features(
    ctx: Context,
    point: list[float],
    tolerance: float = 0.0,
    layer_ids: list[str] | None = None,
    limit: int | None = None,
    crs: str | None = None,
    instance: str | None = None,
) -> dict:
    params: dict[str, Any] = with_optional(
        {"point": point, "tolerance": tolerance, "layer_ids": layer_ids}, limit=limit
    )
    if crs:
        params["crs"] = crs
    return await _send("identify_features", params, instance=instance)


@mcp.tool(
    title="Duplicate Layer",
    description="Duplicate a layer (including its style) under a new name.",
)
async def duplicate_layer(
    ctx: Context,
    layer_id: str,
    new_name: str | None = None,
    instance: str | None = None,
) -> dict:
    return await _send(
        "duplicate_layer",
        {"layer_id": layer_id, "new_name": new_name},
        instance=instance,
    )


@mcp.tool(
    title="Set Layer Order",
    annotations=ToolAnnotations(idempotentHint=True),
    description="Reorder layer tree nodes; tree order is draw order. layer_ids is the ordered "
    "list of layer ids from top (drawn last) to bottom; unlisted layers keep their slots. "
    "Clears any custom draw order (it freezes a snapshot list - layers added later would "
    "silently draw behind everything).",
)
async def set_layer_order(ctx: Context, layer_ids: list[str], instance: str | None = None) -> dict:
    return await _send("set_layer_order", {"layer_ids": layer_ids}, instance=instance)


@mcp.tool(
    title="Create Cartography Layout",
    description="Create a complete print layout in one call: map item, title, subtitle, north arrow, scale bar, legend, and source credits. Page size defaults to A3 landscape (420x297 mm). All positions in mm. Returns layout info with every item ID.",
)
async def create_cartography_layout(
    ctx: Context,
    layout_name: str,
    title: str = "Map",
    subtitle: str | None = None,
    source: str = "OpenStreetMap",
    page_width: float = 420.0,
    page_height: float = 297.0,
    map_margin: float = 15.0,
    legend_width: float = 90.0,
    scalebar_width: float = 100.0,
    instance: str | None = None,
) -> dict:
    """Build a full cartographic print layout by chaining layout commands.

    1. create_layout with the given page size
    2. add_layout_map filling the page (minus margins and legend strip)
    3. add_layout_label title (top, 24pt)
    4. add_layout_label subtitle (optional, below title, 14pt)
    5. add_layout_label north arrow (top-right, "↑ N")
    6. add_layout_scalebar (bottom center)
    7. add_layout_legend (right strip)
    8. add_layout_label source credits (bottom left, 8pt)

    Returns per-step results plus final layout info.
    """
    results: list[dict] = []

    # 1. Create layout
    r = await _send("create_layout", {"name": layout_name}, instance=instance)
    results.append({"step": "create_layout", "result": r})

    # 2. Add map item (fills page minus margins and legend strip)
    map_width = page_width - 2 * map_margin - legend_width - 10
    map_height = page_height - 2 * map_margin - 45
    r = await _send("add_layout_map", {
        "layout_name": layout_name,
        "x": map_margin,
        "y": 50,
        "width": map_width,
        "height": map_height,
    }, instance=instance)
    results.append({"step": "add_layout_map", "result": r})
    map_item_id = ""
    if isinstance(r, dict) and r.get("result") and isinstance(r["result"], dict):
        map_item_id = r["result"].get("id", "")

    # 3. Title label (top center)
    r = await _send("add_layout_label", {
        "layout_name": layout_name,
        "text": title,
        "x": map_margin,
        "y": 10,
        "width": map_width,
        "height": 20,
        "font_size": 24,
        "color": "#000000",
    }, instance=instance)
    results.append({"step": "add_title", "result": r})

    # 4. Subtitle label (optional)
    if subtitle:
        r = await _send("add_layout_label", {
            "layout_name": layout_name,
            "text": subtitle,
            "x": map_margin,
            "y": 33,
            "width": map_width,
            "height": 15,
            "font_size": 14,
            "color": "#555555",
        }, instance=instance)
        results.append({"step": "add_subtitle", "result": r})

    # 5. North arrow (top-right corner)
    r = await _send("add_layout_label", {
        "layout_name": layout_name,
        "text": "↑ N",
        "x": page_width - map_margin - 30,
        "y": 10,
        "width": 30,
        "height": 20,
        "font_size": 18,
        "color": "#000000",
    }, instance=instance)
    results.append({"step": "add_north_arrow", "result": r})

    # 6. Scale bar (bottom center)
    r = await _send("add_layout_scalebar", {
        "layout_name": layout_name,
        "map_item_id": map_item_id,
        "x": map_margin + (map_width - scalebar_width) / 2,
        "y": page_height - 28,
        "width": scalebar_width,
        "height": 12,
        "style": "Single Box",
    }, instance=instance)
    results.append({"step": "add_scalebar", "result": r})

    # 7. Legend (right strip)
    r = await _send("add_layout_legend", {
        "layout_name": layout_name,
        "map_item_id": map_item_id,
        "x": page_width - map_margin - legend_width,
        "y": 50,
        "width": legend_width,
        "height": map_height,
        "title": "Legend",
    }, instance=instance)
    results.append({"step": "add_legend", "result": r})

    # 8. Source credits (bottom left)
    r = await _send("add_layout_label", {
        "layout_name": layout_name,
        "text": f"Source: {source}",
        "x": map_margin,
        "y": page_height - 9,
        "width": map_width,
        "height": 8,
        "font_size": 8,
        "color": "#666666",
    }, instance=instance)
    results.append({"step": "add_credits", "result": r})

    # Final layout info
    r = await _send("get_layout_info", {"layout_name": layout_name}, instance=instance)
    results.append({"step": "get_layout_info", "result": r})

    return {"layout_name": layout_name, "steps": results}


@mcp.tool(
    title="Batch Add Layers",
    description="Add multiple vector, raster, or web layers in a single call. Each entry: "
    "{\"type\": \"vector|raster|web\", \"path|url\": \"...\", \"provider\": \"ogr|gdal\", "
    "\"service\": \"xyz|wms|wfs\" (web only), \"name\": \"...\" (optional)}. "
    "Returns one result per layer.",
)
async def batch_layers(
    ctx: Context,
    layers: list[dict],
    instance: str | None = None,
) -> dict:
    """Add multiple layers to the project in one round-trip."""
    results: list[dict] = []
    for i, entry in enumerate(layers):
        layer_type = entry.get("type", "vector")
        name = entry.get("name", f"layer_{i}")
        try:
            if layer_type == "vector":
                payload = {"path": entry["path"], "provider": entry.get("provider", "ogr")}
                if entry.get("name"):
                    payload["name"] = entry["name"]
                r = await _send("add_vector_layer", payload, instance=instance)
            elif layer_type == "raster":
                payload = {"path": entry["path"], "provider": entry.get("provider", "gdal")}
                if entry.get("name"):
                    payload["name"] = entry["name"]
                r = await _send("add_raster_layer", payload, instance=instance)
            elif layer_type == "web":
                payload = {"url": entry["url"], "service": entry["service"]}
                if entry.get("name"):
                    payload["name"] = entry["name"]
                if entry.get("crs"):
                    payload["crs"] = entry["crs"]
                r = await _send("add_web_layer", payload, instance=instance)
            else:
                r = {"ok": False, "error": f"Unknown layer type: {layer_type}"}
        except Exception as exc:  # noqa: BLE001
            r = {"ok": False, "error": str(exc)}
        results.append({"index": i, "type": layer_type, "name": name, "result": r})
        if isinstance(r, dict):
            inner = r.get("result", r) if isinstance(r.get("result"), dict) else r
            results[-1]["layer_id"] = inner.get("id")
    return {"added": sum(1 for x in results if x["result"] and x["result"].get("ok") is not False), "results": results}


@mcp.tool(
    title="Basemap Gallery",
    description="Add one or more standard basemaps to the project. basemaps: "
    "'osm' (OpenStreetMap), 'satellite' (Esri World Imagery), 'terrain' (Esri Terrain), "
    "'topo' (Esri World Topographic). All are XYZ tile layers in EPSG:3857.",
)
async def basemap_gallery(
    ctx: Context,
    basemaps: list[str] | None = None,
    instance: str | None = None,
) -> dict:
    """Add standard basemap layers. Defaults to ['osm']."""
    gallery = {
        "osm": {
            "url": "https://tile.openstreetmap.org/{z}/{x}/{y}.png",
            "name": "OpenStreetMap",
        },
        "satellite": {
            "url": "https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}",
            "name": "Esri World Imagery",
        },
        "terrain": {
            "url": "https://server.arcgisonline.com/ArcGIS/rest/services/World_Terrain_Base/MapServer/tile/{z}/{y}/{x}",
            "name": "Esri Terrain",
        },
        "topo": {
            "url": "https://server.arcgisonline.com/ArcGIS/rest/services/World_Topo_Map/MapServer/tile/{z}/{y}/{x}",
            "name": "Esri Topographic",
        },
    }
    requested = basemaps or ["osm"]
    results: list[dict] = []
    for key in requested:
        if key not in gallery:
            results.append({"basemap": key, "ok": False, "error": "Unknown basemap"})
            continue
        entry = gallery[key]
        r = await _send(
            "add_web_layer",
            {"url": entry["url"], "service": "xyz", "name": entry["name"]},
            instance=instance,
        )
        results.append({"basemap": key, "name": entry["name"], "result": r})
    return {"added": sum(1 for x in results if x["result"] and x["result"].get("ok") is not False), "results": results}


@mcp.tool(
    title="Quick Map",
    description="Add a layer and zoom the canvas to its extent in one call. "
    "type: 'vector', 'raster', or 'web'.",
)
async def quick_map(
    ctx: Context,
    layer_type: str,
    path: str | None = None,
    url: str | None = None,
    service: str | None = None,
    name: str | None = None,
    provider: str = "ogr",
    instance: str | None = None,
) -> dict:
    """Add a layer then zoom the canvas to its full extent."""
    if layer_type == "vector":
        payload = {"path": path, "provider": provider}
        if name:
            payload["name"] = name
        r = await _send("add_vector_layer", payload, instance=instance)
    elif layer_type == "raster":
        payload = {"path": path, "provider": "gdal"}
        if name:
            payload["name"] = name
        r = await _send("add_raster_layer", payload, instance=instance)
    elif layer_type == "web":
        payload = {"url": url, "service": service or "xyz"}
        if name:
            payload["name"] = name
        r = await _send("add_web_layer", payload, instance=instance)
    else:
        return {"ok": False, "error": f"Unknown layer type: {layer_type}"}

    layer_id = None
    if isinstance(r, dict):
        inner = r.get("result", r) if isinstance(r.get("result"), dict) else r
        layer_id = inner.get("id")

    zoom_result = None
    if layer_id:
        zoom_result = await _send("zoom_to_layer", {"layer_id": layer_id}, instance=instance)

    return {"added": r, "zoom": zoom_result, "layer_id": layer_id}


@mcp.tool(
    title="Create Memory Points",
    description="Create an in-memory point vector layer from a list of [x, y] coordinates "
    "with optional attributes. fields: list of {\"name\": str, \"type\": str} where type is "
    "'string', 'int', 'double', 'bool'. crs defaults to EPSG:4326.",
)
async def create_memory_points(
    ctx: Context,
    name: str,
    points: list[list[float]],
    fields: list[dict] | None = None,
    crs: str = "EPSG:4326",
    instance: str | None = None,
) -> dict:
    """Create a memory point layer from coordinates."""
    payload = {
        "name": name,
        "geometry_type": "Point",
        "crs": crs,
        "fields": fields or [],
    }
    r = await _send("create_memory_layer", payload, instance=instance)
    layer_id = None
    if isinstance(r, dict):
        inner = r.get("result", r) if isinstance(r.get("result"), dict) else r
        layer_id = inner.get("id")

    # Add features if we have a layer
    if layer_id and points:
        features = []
        for pt in points:
            feat = {"geometry_wkt": f"Point({pt[0]} {pt[1]})", "attributes": {}}
            features.append(feat)
        await _send(
            "add_features",
            {"layer_id": layer_id, "features": features},
            instance=instance,
        )

    return {"created": r, "layer_id": layer_id, "feature_count": len(points)}


@mcp.tool(
    title="Reproject Layer",
    description="Reproject a vector or raster layer to a target CRS using QGIS Processing "
    "(native:reprojectlayer for vector, native:warpreproject for raster). "
    "output_path: if omitted, creates an in-memory layer.",
)
async def reproject_layer(
    ctx: Context,
    layer_id: str,
    target_crs: str,
    output_path: str | None = None,
    instance: str | None = None,
) -> dict:
    """Reproject a layer to a target CRS."""
    algorithm = "native:reprojectlayer"
    parameters = {
        "INPUT": layer_id,
        "TARGET_CRS": target_crs,
        "OUTPUT": output_path or "TEMPORARY_OUTPUT",
    }
    r = await _send(
        "execute_processing",
        {"algorithm": algorithm, "parameters": parameters, "load_results": True},
        timeout=60,
        instance=instance,
    )
    return {"algorithm": algorithm, "target_crs": target_crs, "result": r}


@mcp.tool(
    title="Clip By Extent",
    description="Clip a vector layer to a bounding box using QGIS Processing "
    "(native:extractbyextent). extent: [xmin, ymin, xmax, ymax] in the layer's CRS. "
    "output_path: if omitted, creates an in-memory layer.",
)
async def clip_by_extent(
    ctx: Context,
    layer_id: str,
    extent: list[float],
    output_path: str | None = None,
    instance: str | None = None,
) -> dict:
    """Clip a vector layer to a bounding box."""
    if len(extent) != 4:
        return {"ok": False, "error": "extent must be [xmin, ymin, xmax, ymax]"}
    parameters = {
        "INPUT": layer_id,
        "EXTENT": f"{extent[0]},{extent[1]},{extent[2]},{extent[3]}",
        "OUTPUT": output_path or "TEMPORARY_OUTPUT",
    }
    r = await _send(
        "execute_processing",
        {"algorithm": "native:extractbyextent", "parameters": parameters, "load_results": True},
        timeout=60,
        instance=instance,
    )
    return {"layer_id": layer_id, "extent": extent, "result": r}


@mcp.tool(
    title="Export Layout Image",
    description="Export a print layout to an image file (PNG/JPG). dpi defaults to 300. "
    "Returns the output path.",
)
async def export_layout_image(
    ctx: Context,
    layout_name: str,
    output_path: str,
    dpi: int = 300,
    instance: str | None = None,
) -> dict:
    """Export a print layout to an image file."""
    r = await _send(
        "export_layout",
        {
            "layout_name": layout_name,
            "path": output_path,
            "format": "png",
            "dpi": dpi,
        },
        instance=instance,
    )
    return {"layout_name": layout_name, "output_path": output_path, "dpi": dpi, "result": r}


@mcp.tool(
    title="Project Setup",
    description="Complete project setup in one call: create new project, set CRS, add "
    "layers, and create a cartography layout. layers: list of layer entry dicts (see "
    "batch_layers). layout_name: name for the print layout. title: map title. "
    "source: data source credit text.",
)
async def project_setup(
    ctx: Context,
    crs: str,
    layers: list[dict] | None = None,
    layout_name: str = "Cartography",
    title: str = "Map",
    source: str = "OpenStreetMap",
    path: str | None = None,
    instance: str | None = None,
) -> dict:
    """Set up a full QGIS project: project + CRS + layers + layout."""
    results: list[dict] = []
    project_path = path or "/tmp/qgis_mcp_project_setup.qgz"

    # 1. Create new project
    r = await _send("create_new_project", {"path": project_path}, instance=instance)
    results.append({"step": "create_project", "result": r})

    # 2. Set CRS
    r = await _send("set_project_crs", {"crs": crs}, instance=instance)
    results.append({"step": "set_crs", "result": r})

    # 3. Add layers (one by one via QGIS commands, not via batch_layers MCP tool)
    if layers:
        layer_results = []
        for i, entry in enumerate(layers):
            layer_type = entry.get("type", "vector")
            name = entry.get("name", f"layer_{i}")
            try:
                if layer_type == "vector":
                    payload = {"path": entry["path"], "provider": entry.get("provider", "ogr")}
                    if entry.get("name"):
                        payload["name"] = entry["name"]
                    r = await _send("add_vector_layer", payload, instance=instance)
                elif layer_type == "raster":
                    payload = {"path": entry["path"], "provider": "gdal"}
                    if entry.get("name"):
                        payload["name"] = entry["name"]
                    r = await _send("add_raster_layer", payload, instance=instance)
                elif layer_type == "web":
                    payload = {"url": entry["url"], "service": entry["service"]}
                    if entry.get("name"):
                        payload["name"] = entry["name"]
                    if entry.get("crs"):
                        payload["crs"] = entry["crs"]
                    r = await _send("add_web_layer", payload, instance=instance)
                else:
                    r = {"ok": False, "error": f"Unknown layer type: {layer_type}"}
            except Exception as exc:  # noqa: BLE001
                r = {"ok": False, "error": str(exc)}
            layer_results.append({"index": i, "type": layer_type, "name": name, "result": r})
        results.append({"step": "add_layers", "result": {"added": sum(1 for x in layer_results if x["result"].get("ok") is not False), "results": layer_results}})

    # 4. Create cartography layout (inline QGIS commands, not via MCP tool)
    # 4a. Create layout
    r = await _send("create_layout", {"name": layout_name}, instance=instance)
    results.append({"step": "create_layout", "result": r})

    # 4b. Add map item filling the page
    page_w = 420.0
    page_h = 297.0
    margin = 15.0
    legend_w = 90.0
    map_width = page_w - 2 * margin - legend_w - 10
    map_height = page_h - 2 * margin - 45
    r = await _send("add_layout_map", {
        "layout_name": layout_name,
        "x": margin,
        "y": 50,
        "width": map_width,
        "height": map_height,
    }, instance=instance)
    results.append({"step": "add_layout_map", "result": r})
    map_item_id = ""
    if isinstance(r, dict) and r.get("result") and isinstance(r["result"], dict):
        map_item_id = r["result"].get("id", "")

    # 4c. Title label
    r = await _send("add_layout_label", {
        "layout_name": layout_name,
        "text": title,
        "x": margin,
        "y": 10,
        "width": map_width,
        "height": 20,
        "font_size": 24,
        "color": "#000000",
    }, instance=instance)
    results.append({"step": "add_title", "result": r})

    # 4d. North arrow
    r = await _send("add_layout_label", {
        "layout_name": layout_name,
        "text": "\u2191 N",
        "x": page_w - margin - 30,
        "y": 10,
        "width": 30,
        "height": 20,
        "font_size": 18,
        "color": "#000000",
    }, instance=instance)
    results.append({"step": "add_north_arrow", "result": r})

    # 4e. Scale bar
    r = await _send("add_layout_scalebar", {
        "layout_name": layout_name,
        "map_item_id": map_item_id,
        "x": margin + (map_width - 100) / 2,
        "y": page_h - 28,
        "width": 100,
        "height": 12,
        "style": "Single Box",
    }, instance=instance)
    results.append({"step": "add_scalebar", "result": r})

    # 4f. Legend
    r = await _send("add_layout_legend", {
        "layout_name": layout_name,
        "map_item_id": map_item_id,
        "x": page_w - margin - legend_w,
        "y": 50,
        "width": legend_w,
        "height": map_height,
        "title": "Legend",
    }, instance=instance)
    results.append({"step": "add_legend", "result": r})

    # 4g. Source credits
    r = await _send("add_layout_label", {
        "layout_name": layout_name,
        "text": f"Source: {source}",
        "x": margin,
        "y": page_h - 9,
        "width": map_width,
        "height": 8,
        "font_size": 8,
        "color": "#666666",
    }, instance=instance)
    results.append({"step": "add_credits", "result": r})

    # 4h. Final layout info
    r = await _send("get_layout_info", {"layout_name": layout_name}, instance=instance)
    results.append({"step": "get_layout_info", "result": r})

    # 5. Save project (always save since we have a path)
    r = await _send("save_project", {"path": project_path}, instance=instance)
    results.append({"step": "save_project", "result": r})

    return {"crs": crs, "project_path": project_path, "steps": results}


# ---------------------------------------------------------------------------
# Compound tool mode (opt-in via QGIS_MCP_TOOL_MODE=compound)
# ---------------------------------------------------------------------------

_tool_mode = os.environ.get("QGIS_MCP_TOOL_MODE", "granular")
# Tools whose command differs from their name; list_qgis_instances sends none.
_tool_commands = {"render_map": "render_map_base64", "batch_commands": "batch"}
# The commands the granular tools send: what QGIS_MCP_ALLOW=* stands for, and
# what a name in QGIS_MCP_ALLOW / QGIS_MCP_DENY is checked against.
# Commands only the qgis://layers/{id}/info and /schema resources send.
_RESOURCE_COMMANDS = {"get_layer_info", "get_layer_schema"}
_known_commands = {
    _tool_commands.get(_name, _name)
    for _name in mcp._tool_manager._tools
    if _name != "list_qgis_instances"
} | _RESOURCE_COMMANDS
try:
    _allowed_commands = allowed_commands(os.environ, _known_commands)
except ValueError as exc:
    raise SystemExit(str(exc)) from exc
if token_required(os.environ) and not os.environ.get("QGIS_MCP_TOKEN", "").strip():
    raise SystemExit(
        "QGIS_MCP_REQUIRE_TOKEN (or QGIS_MCP_MODE=restricted) needs QGIS_MCP_TOKEN "
        "set here and in QGIS."
    )
if _tool_mode == "compound":
    if _allowed_commands is not None:
        # A compound tool groups commands, so it cannot be filtered per command.
        raise SystemExit(
            "QGIS_MCP_MODE=restricted does not support QGIS_MCP_TOOL_MODE=compound; "
            "use granular mode."
        )
    # Compound tools carry no `instance` parameter, so every call would silently
    # go to the implicit instance while multi-instance config suggested
    # otherwise - a wrong-instance write with no error is worse than refusing to
    # start. Refuse the unsupported combination instead; single-instance
    # compound mode is unaffected.
    _compound_instances = get_instances()
    if len(_compound_instances) > 1:
        raise SystemExit(
            "QGIS_MCP_TOOL_MODE=compound does not support multiple instances "
            f"(QGIS_MCP_INSTANCES defines {len(_compound_instances)}: "
            f"{', '.join(_compound_instances)}). Compound tools cannot select an "
            "instance, so every call would silently target "
            f"{implicit_instance(_compound_instances)!r}. Use granular mode for "
            "multi-instance setups, or configure a single instance."
        )

    from qgis_mcp.compound_tools import register_compound_tools

    # Replace granular tools with compound tools
    mcp._tool_manager._tools.clear()
    register_compound_tools(mcp, _send, _confirm_destructive)
    logger.info(f"Compound tool mode: {len(mcp._tool_manager._tools)} tools registered")


if _allowed_commands is not None:
    for _name in list(mcp._tool_manager._tools):
        if (
            _name != "list_qgis_instances"
            and _tool_commands.get(_name, _name) not in _allowed_commands
        ):
            del mcp._tool_manager._tools[_name]
    logger.info(f"Restricted mode: {len(mcp._tool_manager._tools)} tools registered")


def _strip_schema_titles() -> None:
    """Drop redundant auto-generated 'title' keys from tool input schemas.

    Pydantic adds a display 'title' to the schema and every property (e.g. the
    param ``layer_id`` gets ``"title": "Layer Id"``) that just restates the name.
    It is sent to the client on every turn but carries no information, so removing
    it trims ~2k tokens off the granular tool schema with no behavior change.
    """

    def clean(node: object) -> None:
        if isinstance(node, dict):
            node.pop("title", None)
            for key in ("properties", "$defs", "definitions"):
                for sub in node.get(key, {}).values():
                    clean(sub)
            for key in ("items", "additionalProperties"):
                if isinstance(node.get(key), dict):
                    clean(node[key])
            for key in ("anyOf", "allOf", "oneOf"):
                for sub in node.get(key, []):
                    clean(sub)

    for tool in mcp._tool_manager._tools.values():
        clean(tool.parameters)


def _strip_instance_param() -> None:
    """Drop the ``instance`` property from tool schemas when only one exists.

    With a single instance there is nothing to route, so advertising ``instance``
    on every tool is pure overhead: it grows the tool list sent on every turn by
    ~17% (45.8k -> 53.7k chars) for the majority of users, who run one QGIS. The
    Python parameter stays and keeps defaulting to None, which resolves to that
    single instance, so behaviour is identical - only the advertised schema
    shrinks. Restored as soon as a second instance is configured.

    Same mechanism as _strip_schema_titles() above, and applied after it.
    """
    try:
        if len(get_instances()) > 1:
            return
    except ValueError:
        # An invalid configuration surfaces on the first tool call, as in the
        # lifespan handler - don't decide anything here.
        return

    for tool in mcp._tool_manager._tools.values():
        properties = tool.parameters.get("properties")
        if properties:
            properties.pop("instance", None)


_strip_schema_titles()
_strip_instance_param()


# ===========================================================================
# MCP COMPLETIONS
# ===========================================================================

_completion_cache: list[str] = []
_completion_cache_at: float = 0.0
_COMPLETION_TTL: float = 10.0  # seconds - avoids hitting QGIS on every keystroke


@mcp.completion()
async def handle_completion(ref, argument: CompletionArgument, context=None):
    """Auto-complete layer_id arguments with available layer IDs.

    Uses a TTL cache to avoid querying QGIS on every keystroke.
    """
    global _completion_cache, _completion_cache_at

    if argument.name == "layer_id":
        try:
            now = time.monotonic()
            if now - _completion_cache_at >= _COMPLETION_TTL or not _completion_cache:
                result = await _send("get_layers", {"limit": 200, "offset": 0})
                layers = result.get("layers", [])
                _completion_cache = [layer["id"] for layer in layers]
                _completion_cache_at = now
            ids = _completion_cache
            if argument.value:
                prefix = argument.value.lower()
                ids = [lid for lid in ids if prefix in lid.lower()]
            return Completion(values=ids[:50])
        except Exception:
            return None
    return None


# ===========================================================================
# MCP RESOURCES
# ===========================================================================


# Resource URIs carry no instance segment, so all of these read the implicit
# instance. With several instances configured that is a silent choice, so each
# description says which one it reads and points at the tool for the rest.
_IMPLICIT = " (implicit instance - use the equivalent tool with instance= for another)"


@mcp.resource(
    "qgis://info",
    name="qgis_info",
    description="QGIS version, profile, and plugin count" + _IMPLICIT,
)
async def qgis_info_resource() -> str:
    return json.dumps(await _send("get_qgis_info"))


@mcp.resource(
    "qgis://project",
    name="project_info",
    description="Current project metadata, CRS, layer count, layer summary" + _IMPLICIT,
)
async def project_info_resource() -> str:
    return json.dumps(await _send("get_project_info"))


@mcp.resource(
    "qgis://layers",
    name="layer_list",
    description="All layers with IDs, names, types, visibility" + _IMPLICIT,
)
async def layers_resource() -> str:
    return json.dumps(await _send("get_layers"))


@mcp.resource(
    "qgis://layers/{layer_id}/info",
    name="layer_info",
    description="Detailed layer info: CRS, extent, fields, feature count, source, provider"
    + _IMPLICIT,
)
async def layer_info_resource(layer_id: str) -> str:
    return json.dumps(await _send("get_layer_info", {"layer_id": layer_id}))


@mcp.resource(
    "qgis://layers/{layer_id}/features",
    name="layer_features",
    description="Sample features (first 10) from a vector layer" + _IMPLICIT,
)
async def layer_features_resource(layer_id: str) -> str:
    return json.dumps(await _send("get_layer_features", {"layer_id": layer_id, "limit": 10}))


@mcp.resource(
    "qgis://layers/{layer_id}/schema",
    name="layer_schema",
    description="Field names, types, and lengths for a vector layer" + _IMPLICIT,
)
async def layer_schema_resource(layer_id: str) -> str:
    return json.dumps(await _send("get_layer_schema", {"layer_id": layer_id}))


@mcp.resource(
    "qgis://llms.txt",
    name="llms_context",
    description="Capabilities summary for LLM context - lists all tools, resources, and usage tips",
)
def llms_context_resource() -> str:
    return """# QGIS MCP - LLM Context

## Overview
QGIS MCP connects QGIS Desktop to LLMs via the Model Context Protocol.
126 tools for project management, layer operations, feature editing, styling, processing, and more.

## Quick Start
1. `ping` - verify connectivity
2. `diagnose` - check full stack health (versions, providers, clients)
3. `get_project_info` - understand current project
4. `get_layers` - list available layers
5. `get_layer_features` - inspect data (expression filtering, pagination)
6. `render_map` or `get_canvas_screenshot` - see the map

## Tool Categories
- **Info**: ping, diagnose, get_qgis_info, get_project_info
- **Project**: load_project, create_new_project, save_project, set_project_crs
- **Layers**: get_layers, add_vector_layer, add_raster_layer, add_web_layer, remove_layer, find_layer, create_memory_layer
- **Active Layer**: get_active_layer, set_active_layer
- **Visibility**: set_layer_visibility, zoom_to_layer
- **Features**: get_layer_features (max 50, filter with expressions), get_field_statistics, add_table_join
- **Fields**: add_field, delete_field, rename_field
- **Editing**: add_features, update_features, update_feature_geometry, delete_features
- **Edit sessions**: start_editing, commit_edits, rollback_edits, get_edit_status, undo_edits, redo_edits (feature writes are buffered and undoable while a session is open)
- **Selection**: select_features, get_selection, clear_selection
- **Styling**: set_layer_style (single/categorized/graduated, vector only), set_raster_style (singleband_pseudocolor/singleband_gray/multiband_color/hillshade), apply_style_qml, save_style_qml
- **Labeling**: get_layer_labeling, set_layer_labeling (field, font_size, color), get_label_diagnostics (detect dropped/colliding labels on canvas or layout)
- **Canvas**: get_canvas_extent, set_canvas_extent, get_canvas_screenshot, get_canvas_scale, set_canvas_scale
- **Raster**: get_raster_info
- **Processing**: execute_processing, list_processing_algorithms, get_algorithm_help, create_processing_model
- **Background jobs**: start_processing_job, get_processing_job, cancel_processing_job (no time limit, QGIS stays usable)
- **Session**: create_checkpoint, list_checkpoints, restore_checkpoint (undo a whole sequence of changes), export_session (replayable PyQGIS script)
- **Rendering**: render_map (re-render to image), get_canvas_screenshot (fast grab)
- **Code**: execute_code (arbitrary PyQGIS)
- **Batch**: batch_commands (multiple commands in one round-trip)
- **Layouts**: list_layouts, export_layout, create_layout, add_layout_map, add_layout_label, add_layout_legend, add_layout_scalebar, add_layout_picture, add_layout_table, get_layout_info, remove_layout
- **Atlas**: configure_atlas (coverage layer), export_atlas (one page per feature)
- **Query**: execute_sql (SQL across layers via virtual layer), evaluate_expression (scalar/aggregate), identify_features (features at a point)
- **Layer mgmt**: duplicate_layer, set_layer_order
- **Logging**: get_message_log
- **Plugins**: list_plugins, get_plugin_info, reload_plugin
- **Layer Tree**: get_layer_tree, create_layer_group, move_layer_to_group
- **Properties**: set_layer_property, get_layer_extent
- **CRS**: get_layer_crs, set_layer_crs, transform_coordinates
- **Variables**: get_project_variables, set_project_variable
- **Expression**: validate_expression, evaluate_expression
- **Settings**: get_setting, set_setting
- **Bookmarks**: get_bookmarks, add_bookmark, remove_bookmark
- **Map Themes**: get_map_themes, add_map_theme, remove_map_theme, apply_map_theme
- **Connections**: list_connections, create_postgresql_connection, list_connection_tables, add_layer_from_connection, import_layer_to_connection, execute_connection_sql (saved PostgreSQL/GeoPackage/... connections from the Browser panel)

## Tips
- **World basemap**: QGIS ships with a built-in world map. In the QGIS UI, \
type "world" in the locator bar (bottom of screen) to find and open it. Via MCP: \
use `execute_code` to resolve `QgsApplication.pkgDataPath() + "/resources/data/world_map.gpkg"`, \
then pass that path to `add_vector_layer` to load it as a background for spatial context.
- **Map themes**: save/restore layer visibility presets - useful for toggling between views.
- **Bookmarks**: save named extents for quick navigation to areas of interest.

## Key Patterns
- Layer IDs are used to reference layers (get them from get_layers or find_layer)
- Features are flat dicts: {"_fid": 1, "name": "Berlin", "_geometry": "POINT(...)"}
- Use expressions for server-side filtering: "population > 1000000"
- Processing algorithms: search with list_processing_algorithms, get params with get_algorithm_help
- render_map returns inline images; get_canvas_screenshot is faster (no re-render)
- Destructive operations (remove_layer, delete_features, set_setting) may ask for confirmation
- Use diagnose to troubleshoot connection or version issues

## Resources (read-only data)
- qgis://info - QGIS version info
- qgis://project - project metadata
- qgis://layers - all layers
- qgis://layers/{id}/info - layer details
- qgis://layers/{id}/features - sample features
- qgis://layers/{id}/schema - field schema
- qgis://llms.txt - this context file

## Multiple QGIS Instances
One MCP server can address several running QGIS windows. They are configured with \
`QGIS_MCP_INSTANCES` (e.g. `default=9876,b=9877`); pass `instance="b"` to any tool to \
target that window. Omitting the argument targets the instance named `default`. Call \
`list_qgis_instances` for the configured names, their host/port, and whether each is \
currently reachable - a name that is not configured is rejected with the valid names.

## Environment Variables
- QGIS_MCP_HOST - server host (default: localhost)
- QGIS_MCP_PORT - server port (default: 9876)
- QGIS_MCP_INSTANCES - comma-separated "name=port" or "name=host:port" list of QGIS \
instances (default: unset = a single instance named "default" from QGIS_MCP_HOST/PORT)
- QGIS_MCP_TOKEN - optional shared secret; when set, must match the plugin's value (default: unset = no auth)
- QGIS_MCP_TRANSPORT - "stdio" (default) or "streamable-http"
- QGIS_MCP_HTTP_TOKEN - bearer token the streamable-http endpoint requires ("Authorization: Bearer <token>"); mandatory there when QGIS_MCP_TOKEN is set (default: unset = no auth)
- QGIS_MCP_MODE - "restricted" allows only read-only tools; QGIS_MCP_ALLOW / QGIS_MCP_DENY (comma-separated command names) adjust it. Set it in QGIS too (default: unset = everything)
- QGIS_MCP_TOOL_MODE - "granular" (default, 126 tools) or "compound" (27 grouped tools)
- QGIS_MCP_LOG_FILE - log file path (default: ~/.local/share/qgis-mcp/server.log)
- QGIS_MCP_LOG_LEVEL - file log level (default: INFO)
"""


# ===========================================================================
# MCP PROMPTS
# ===========================================================================


@mcp.prompt(
    name="analyze_layer",
    description="Deeply inspect a layer's schema, sample data, and compute detailed field statistics",
)
def analyze_layer_prompt(layer_id: str) -> list[UserMessage]:
    return [
        UserMessage(
            content=f"Perform a comprehensive analysis of the layer with ID '{layer_id}':\n"
            f"1. Read resource qgis://layers/{layer_id}/info for general metadata (CRS, extent, count)\n"
            f"2. Read resource qgis://layers/{layer_id}/schema to understand field types and constraints\n"
            f"3. Read resource qgis://layers/{layer_id}/features to inspect representative sample data\n"
            f"4. For each numeric field, call get_field_statistics to understand the data distribution (min, max, mean, etc.)\n"
            f"5. For categorical fields, identify unique values and their prevalence\n"
            f"6. Provide a detailed summary including: geometry validity, projection suitability, data quality, and potential analysis use cases"
        )
    ]


@mcp.prompt(
    name="spatial_analysis",
    description="Run a spatial operation between two layers with CRS validation",
)
def spatial_analysis_prompt(
    input_layer: str, overlay_layer: str, operation: str
) -> list[UserMessage]:
    return [
        UserMessage(
            content=f"Perform a spatial {operation} between layers:\n"
            f"- Input: {input_layer}\n"
            f"- Overlay: {overlay_layer}\n"
            f"Steps:\n"
            f"1. Get info for both layers (get_layers or qgis://layers/ID/info)\n"
            f"2. Verify both layers are vector layers with compatible geometry types\n"
            f"3. Check that CRS matches; if not, reproject one layer first\n"
            f"4. Use execute_processing with the appropriate algorithm (e.g. native:intersection, native:union)\n"
            f"5. Report the result layer's feature count and fields"
        )
    ]


@mcp.prompt(
    name="create_processing_model",
    description="Translate a natural-language workflow description into a saved QGIS Processing Model",
)
def create_processing_model_prompt(description: str) -> list[UserMessage]:
    return [
        UserMessage(
            content=(
                "Build a QGIS Processing Model that implements this workflow:\n\n"
                f'"{description}"\n\n'
                "Call the `create_processing_model` tool ONCE. Algorithm lookup and parameter "
                "validation happen inside the plugin against QGIS's Processing registry - do NOT "
                "call `list_processing_algorithms` or `get_algorithm_help`. For each step pass a "
                "concise `algorithm` keyword (e.g. 'buffer', 'centroids', 'clip') or a full id; "
                "if a keyword is ambiguous the tool returns the candidate list so you can retry "
                "with a more specific hint. Reference model inputs as '@name', earlier step "
                "outputs as '$step_id.OUTPUT', and QGIS expressions as '=expr'. "
                "The model is always saved into the QGIS user models folder and registered in the "
                "Processing Toolbox; if the requested name is taken the tool appends a numeric "
                "suffix and returns the actual filename used. "
                "After the call, summarize the resolved_steps it returned and tell the user the "
                "final model name so they can find it in the toolbox."
            )
        )
    ]


@mcp.prompt(
    name="style_map", description="Create a thematic map with categorized or graduated symbology"
)
def style_map_prompt(layer_id: str, field: str) -> list[UserMessage]:
    return [
        UserMessage(
            content=f"Style layer '{layer_id}' based on field '{field}':\n"
            f"1. Get the layer schema and sample data to understand the field values\n"
            f"2. Call get_field_statistics for '{field}' to understand the data distribution\n"
            f"3. If the field is categorical, use set_layer_style with style_type='categorized'\n"
            f"4. If the field is numeric, use set_layer_style with style_type='graduated'\n"
            f"5. Refresh the canvas and render a preview image with render_map"
        )
    ]


# ===========================================================================
# Entry point
# ===========================================================================


def http_token(environ) -> str | None:
    """The bearer token the streamable-http endpoint requires, or None for none.

    The endpoint forwards every request to QGIS with QGIS_MCP_TOKEN attached, so
    with a socket token set an open endpoint would hand any local process (or
    other user on the machine) the access that token was set to withhold. Then,
    and whenever a token is required (QGIS_MCP_REQUIRE_TOKEN, restricted mode),
    QGIS_MCP_HTTP_TOKEN must be set too, or the server refuses to start.
    """
    token = environ.get("QGIS_MCP_HTTP_TOKEN", "").strip()
    if token:
        return token
    if environ.get("QGIS_MCP_TOKEN", "").strip() or token_required(environ):
        raise SystemExit(
            "QGIS_MCP_TRANSPORT=streamable-http with QGIS_MCP_TOKEN set (or a token required) "
            "needs QGIS_MCP_HTTP_TOKEN as well: without it, anything that can reach the HTTP "
            "port would use QGIS with the socket token. Set QGIS_MCP_HTTP_TOKEN and send it "
            "as 'Authorization: Bearer <token>'."
        )
    return None


class BearerTokenMiddleware:
    """ASGI middleware: refuse every HTTP request without ``Authorization: Bearer <token>``.

    Lifespan and other non-HTTP scopes pass through, so the session manager the
    MCP app starts in its lifespan still runs. The compare is constant-time.
    """

    def __init__(self, app, token: str):
        self.app = app
        self._expected = f"Bearer {token}".encode()

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        given = dict(scope.get("headers") or []).get(b"authorization", b"")
        if secrets.compare_digest(given, self._expected):
            await self.app(scope, receive, send)
            return
        body = b'{"error": "unauthorized"}'
        await send(
            {
                "type": "http.response.start",
                "status": 401,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"content-length", str(len(body)).encode()),
                    (b"www-authenticate", b"Bearer"),
                ],
            }
        )
        await send({"type": "http.response.body", "body": body})


def _run_http_with_token(token: str) -> None:  # pragma: no cover - binds a port
    """What ``mcp.run(transport="streamable-http")`` does, behind the bearer check.

    mcp 1.x keeps host/port in ``mcp.settings``; 2.x takes them as run()
    arguments, defaulting to the same 127.0.0.1:8000 used here.
    """
    import uvicorn

    settings = mcp.settings
    config = uvicorn.Config(
        BearerTokenMiddleware(mcp.streamable_http_app(), token),
        host=getattr(settings, "host", "127.0.0.1"),
        port=getattr(settings, "port", 8000),
        log_level=settings.log_level.lower(),
    )
    uvicorn.Server(config).run()


def main():
    transport = os.environ.get("QGIS_MCP_TRANSPORT", "stdio")
    if transport == "streamable-http":
        token = http_token(os.environ)
        if token:
            _run_http_with_token(token)
        else:
            mcp.run(transport="streamable-http")
    else:
        mcp.run()


if __name__ == "__main__":
    main()
