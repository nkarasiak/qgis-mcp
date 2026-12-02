"""QGIS_MCP_ALLOW=*: restricted mode that refuses only what QGIS_MCP_DENY names.

Refusing execute_code and the SQL tools while keeping everything else should not
take a QGIS_MCP_ALLOW listing eighty commands.
"""

import os
import subprocess
import sys

import pytest
from test_wire import wire

from qgis_mcp import protocol

SRC = os.path.join(os.path.dirname(__file__), "..", "src")
KNOWN = {"ping", "execute_code", "execute_sql", "add_web_layer", "add_vector_layer"}
DENY = "execute_code,execute_sql"


@pytest.mark.parametrize("side", [wire, protocol], ids=["plugin", "server"])
def test_star_stands_for_every_known_command(side):
    allowed = side.allowed_commands(
        {"QGIS_MCP_MODE": "restricted", "QGIS_MCP_ALLOW": "*", "QGIS_MCP_DENY": DENY}, KNOWN
    )

    assert {"add_web_layer", "add_vector_layer", "ping"} <= allowed
    assert not {"execute_code", "execute_sql"} & allowed


@pytest.mark.parametrize("side", [wire, protocol], ids=["plugin", "server"])
def test_star_mixes_with_names_and_deny_still_wins(side):
    allowed = side.allowed_commands(
        {"QGIS_MCP_MODE": "restricted", "QGIS_MCP_ALLOW": "ping, *", "QGIS_MCP_DENY": "ping"},
        KNOWN,
    )

    assert "ping" not in allowed and "execute_code" in allowed


@pytest.mark.parametrize("side", [wire, protocol], ids=["plugin", "server"])
@pytest.mark.parametrize(
    ("environ", "known"),
    [
        ({"QGIS_MCP_MODE": "restricted", "QGIS_MCP_ALLOW": "*"}, None),  # nothing to expand
        ({"QGIS_MCP_ALLOW": "*"}, KNOWN),  # still needs the mode
        (
            {"QGIS_MCP_MODE": "restricted", "QGIS_MCP_ALLOW": "*", "QGIS_MCP_DENY": "execute_cod"},
            KNOWN,
        ),
    ],
)
def test_star_never_widens_by_accident(side, environ, known):
    with pytest.raises(ValueError):
        side.allowed_commands(environ, known)


def test_both_sides_agree():
    environ = {"QGIS_MCP_MODE": "restricted", "QGIS_MCP_ALLOW": "*", "QGIS_MCP_DENY": DENY}
    assert wire.ALL_COMMANDS == protocol.ALL_COMMANDS == "*"
    assert wire.allowed_commands(environ, KNOWN) == protocol.allowed_commands(environ, KNOWN)


def test_the_plugin_expands_star_to_its_commands(plugin_handlers, monkeypatch):
    import qgis_mcp_plugin.server as mod
    from qgis_mcp_plugin.registry import COMMANDS

    monkeypatch.setenv("QGIS_MCP_MODE", "restricted")
    monkeypatch.setenv("QGIS_MCP_TOKEN", "t")
    monkeypatch.setenv("QGIS_MCP_ALLOW", "*")
    monkeypatch.setenv("QGIS_MCP_DENY", DENY)
    server = mod.QgisMCPServer(host="127.0.0.1", port=0)
    try:
        assert server.start() is True, server.start_error
        assert server._allowed == frozenset(COMMANDS) - {"execute_code", "execute_sql"}
        refused = server._dispatch({"type": "execute_code", "params": {"code": "1"}})
        assert refused["status"] == "error" and "restricted" in refused["message"]
    finally:
        server.stop()


def _server_tools(**environ):
    env = {
        **{k: v for k, v in os.environ.items() if not k.startswith("QGIS_MCP_")},
        "QGIS_MCP_MODE": "restricted",
        "QGIS_MCP_TOKEN": "t",
        "PYTHONPATH": SRC,
        **environ,
    }
    code = "import qgis_mcp.server as s; print(' '.join(sorted(s.mcp._tool_manager._tools)))"
    return subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True)


def test_the_server_shows_every_tool_but_the_denied_ones():
    everything = _server_tools(QGIS_MCP_ALLOW="*")
    assert everything.returncode == 0, everything.stderr
    restricted = _server_tools(
        QGIS_MCP_ALLOW="*", QGIS_MCP_DENY="execute_code,execute_sql,execute_connection_sql"
    )
    assert restricted.returncode == 0, restricted.stderr

    assert set(everything.stdout.split()) - set(restricted.stdout.split()) == {
        "execute_code",
        "execute_sql",
        "execute_connection_sql",
    }
    assert "add_web_layer" in restricted.stdout.split()


def test_the_server_refuses_a_misspelt_deny():
    proc = _server_tools(QGIS_MCP_ALLOW="*", QGIS_MCP_DENY="execute_cod")
    assert proc.returncode != 0
    assert "execute_cod" in proc.stderr
