"""The MCP tools leave out a size the caller did not give (#63, point 4).

limit, width and height are sent only when the caller passes them, so the
plugin applies its own default, or its read cap (QGIS_MCP_MAX_ROWS,
QGIS_MCP_MAX_IMAGE_SIDE) when that is lower. Sending the default as if it had
been asked for made a default call fail under a cap below it.
"""

import inspect
from unittest.mock import AsyncMock

import pytest
from conftest import make_ctx

import qgis_mcp.server as srv
from qgis_mcp.compound_tools import FastMCP, register_compound_tools

RENDERED = {"base64_data": "iVBOR==", "mime_type": "image/png", "width": 640, "height": 480}

# (tool, required arguments, command, size parameters)
GRANULAR = [
    ("get_layer_features", {"layer_id": "L"}, "get_layer_features", {"limit": 5}),
    ("get_unique_values", {"layer_id": "L", "field": "f"}, "get_unique_values", {"limit": 5}),
    ("identify_features", {"point": [0.0, 0.0]}, "identify_features", {"limit": 5}),
    ("execute_sql", {"query": "select 1"}, "execute_sql", {"limit": 5}),
    ("render_map", {}, "render_map_base64", {"width": 320, "height": 200}),
]


def _sent(mock_connection):
    (command, params), _ = mock_connection.send_command.call_args
    return command, params


@pytest.mark.asyncio
@pytest.mark.parametrize(("tool", "args", "command", "sizes"), GRANULAR)
async def test_a_left_out_size_is_not_sent(mock_connection, tool, args, command, sizes):
    mock_connection.returns(RENDERED if tool == "render_map" else {"features": []})

    await getattr(srv, tool)(make_ctx(), **args)

    sent_command, params = _sent(mock_connection)
    assert sent_command == command
    assert not set(sizes) & set(params)


@pytest.mark.asyncio
@pytest.mark.parametrize(("tool", "args", "command", "sizes"), GRANULAR)
async def test_a_given_size_is_sent_as_is(mock_connection, tool, args, command, sizes):
    mock_connection.returns(RENDERED if tool == "render_map" else {"features": []})

    await getattr(srv, tool)(make_ctx(), **args, **sizes)

    _, params = _sent(mock_connection)
    assert {k: params[k] for k in sizes} == sizes


@pytest.mark.asyncio
async def test_execute_connection_sql_leaves_out_the_limit(monkeypatch):
    send = AsyncMock(return_value={"rows": []})
    monkeypatch.setattr(srv, "_send", send)
    monkeypatch.setattr(srv, "_confirm_destructive", AsyncMock(return_value=True))

    await srv.execute_connection_sql(
        make_ctx(), provider="postgres", connection="c", sql="select 1"
    )
    assert "limit" not in send.call_args.args[1]

    await srv.execute_connection_sql(
        make_ctx(), provider="postgres", connection="c", sql="select 1", limit=7
    )
    assert send.call_args.args[1]["limit"] == 7


@pytest.mark.asyncio
async def test_render_map_reports_the_size_the_plugin_rendered(mock_connection, tmp_path):
    """A cap may have set the size, so the answer says what was drawn, not what was asked."""
    mock_connection.returns(RENDERED)

    content = await srv.render_map(make_ctx(), path=str(tmp_path / "m.png"))

    assert '"width": 640' in content[1].text and '"height": 480' in content[1].text


def _compound(send):
    mcp = FastMCP("read-caps-compound-test")
    register_compound_tools(mcp, _send=send, _confirm_destructive=AsyncMock(return_value=True))
    return mcp


COMPOUND = [
    ("features", "get", {"layer_id": "L"}, {"limit": 5}),
    ("field", "unique_values", {"layer_id": "L", "field": "f"}, {"limit": 5}),
    (
        "connection",
        "execute_sql",
        {"provider": "postgres", "connection": "c", "sql": "select 1"},
        {"limit": 5},
    ),
    ("render", "map", {}, {"width": 320, "height": 200}),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(("tool", "action", "params", "sizes"), COMPOUND)
async def test_compound_actions_send_a_size_only_when_given(tool, action, params, sizes):
    send = AsyncMock(return_value=RENDERED if tool == "render" else {"features": []})
    fn = _compound(send)._tool_manager.get_tool(tool).fn

    await fn(ctx=make_ctx(), action=action, params=dict(params))
    assert not set(sizes) & set(send.call_args.args[1])

    await fn(ctx=make_ctx(), action=action, params={**params, **sizes})
    assert {k: send.call_args.args[1][k] for k in sizes} == sizes


# The defaults the tool descriptions announce, which the plugin now applies alone.
DOCUMENTED_DEFAULTS = {
    "get_layer_features": {"limit": 10},
    "get_unique_values": {"limit": 1000},
    "identify_features": {"limit": 10},
    "execute_sql": {"limit": 1000},
    "execute_connection_sql": {"limit": 100},
    "render_map_base64": {"width": 800, "height": 600},
}


@pytest.mark.parametrize(("command", "defaults"), DOCUMENTED_DEFAULTS.items())
def test_the_plugin_defaults_are_the_documented_ones(plugin_handlers, command, defaults):
    import qgis_mcp_plugin.server as plugin

    parameters = inspect.signature(getattr(plugin.QgisMCPServer, command)).parameters
    assert {name: parameters[name].default for name in defaults} == defaults
