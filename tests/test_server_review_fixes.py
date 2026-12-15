"""Regression tests for the MCP server review fixes: retries, error text, batch timeout, busy lock."""

import asyncio
import os
import socket
import threading
from unittest.mock import patch

import pytest
from conftest import make_ctx

import qgis_mcp.server as srv
from qgis_mcp.helpers import HEADER_STRUCT, TIMEOUT_LONG
from qgis_mcp.server import ToolError, _send_sync


def test_rejected_response_is_not_retried(clean_pool, connected):
    """The request reached QGIS, so an unreadable response must not re-run the command."""
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(5)
    listener.settimeout(0.5)
    port = listener.getsockname()[1]
    requests = []
    stop = threading.Event()

    def serve():
        while not stop.is_set():
            try:
                conn, _ = listener.accept()
            except OSError:
                continue
            with conn:
                if conn.recv(65536):
                    requests.append(1)
                    # Bigger than any cap the client accepts.
                    conn.sendall(HEADER_STRUCT.pack(100 * 1024 * 1024))

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    connected("default")
    try:
        with (
            patch.dict(os.environ, {"QGIS_MCP_PORT": str(port)}, clear=True),
            patch("qgis_mcp.server.time.sleep"),
            pytest.raises(ConnectionError) as caught,
        ):
            _send_sync("execute_code", {"code": "print('x' * 10**8)"}, timeout=5)
    finally:
        stop.set()
        thread.join(timeout=5)
        listener.close()
    assert len(requests) == 1
    assert "too large" in str(caught.value)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure",
    [
        ConnectionError("Could not connect to QGIS instance 'default' at localhost:9876."),
        srv.CommandTimeout("Socket operation timed out after 60s"),
        ValueError("Unknown QGIS instance: 'b'. Configured instances: default"),
    ],
)
async def test_send_raises_tool_error_with_the_text(failure):
    """mcp >= 2.1 blanks every non-ToolError's text, so _send must not leak one."""
    with (
        patch("qgis_mcp.server._send_sync", side_effect=failure),
        pytest.raises(ToolError, match=str(failure)[:20]) as caught,
    ):
        await srv._send("ping")
    assert caught.value.__cause__ is failure


@pytest.mark.asyncio
async def test_list_instances_bad_config_is_a_tool_error():
    with (
        patch.dict(os.environ, {"QGIS_MCP_INSTANCES": "a=notaport"}, clear=True),
        pytest.raises(ToolError, match="QGIS_MCP_INSTANCES port"),
    ):
        await srv.list_qgis_instances(make_ctx())


@pytest.mark.asyncio
async def test_batch_socket_timeout_covers_every_plugin_deadline(mock_connection):
    mock_connection.returns([])
    commands = [
        {"type": "execute_processing", "params": {"algorithm": "a", "timeout": 300}},
        {"type": "execute_processing", "params": {"algorithm": "b"}},
        {"type": "get_layers", "params": {}},
    ]
    await srv.batch_commands(make_ctx(), commands)
    timeout = mock_connection.send_command.call_args.kwargs["timeout"]
    assert timeout >= 300 + 55 + 5
    assert srv.batch_timeout([{"type": "get_layers"}]) == TIMEOUT_LONG


@pytest.mark.asyncio
async def test_list_instances_does_not_wait_on_a_busy_instance(connected):
    """A long call from this server holds the lock; listing reports busy instead of hanging."""
    connected("default")
    lock = srv._get_instance_lock("default")
    lock.acquire()
    try:
        with (
            patch.dict(os.environ, {}, clear=True),
            patch("qgis_mcp.server._probe_instance", return_value=True),
            patch("qgis_mcp.server._IDENTITY_TIMEOUT", 0.2),
        ):
            result = await asyncio.wait_for(srv.list_qgis_instances(make_ctx()), timeout=3)
    finally:
        lock.release()
    entry = result["instances"][0]
    assert entry["reachable"] is True
    assert entry["busy"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize("commands", [[{"type": ["ping"]}], [{"type": {"a": 1}}], ["ping"], "ping"])
async def test_a_malformed_batch_is_a_tool_error_not_a_masked_type_error(mock_connection, commands):
    with pytest.raises(srv.ToolError, match="must be"):
        await srv.batch_commands(make_ctx(), commands)
    mock_connection.send_command.assert_not_called()


def test_restricted_mode_serves_the_layer_resources():
    """qgis://layers/{id}/info and /schema send commands no tool sends: restricted
    mode refused them, and naming one in QGIS_MCP_ALLOW made the server exit."""
    from qgis_mcp.protocol import READ_ONLY_COMMANDS, allowed_commands

    assert {"get_layer_info", "get_layer_schema"} <= READ_ONLY_COMMANDS
    env = {"QGIS_MCP_MODE": "restricted", "QGIS_MCP_DENY": "get_layer_schema"}
    allowed = allowed_commands(env, srv._known_commands)
    assert "get_layer_info" in allowed and "get_layer_schema" not in allowed
