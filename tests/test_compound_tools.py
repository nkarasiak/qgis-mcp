"""Compound tool mode (QGIS_MCP_TOOL_MODE=compound): schema, dispatch, parity, instance refusal."""

import os
import re
import subprocess
import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
from conftest import COMPOUND_TOOL_COUNT, make_ctx
from mcp_compat import connect, schema

from qgis_mcp.compound_tools import FastMCP, register_compound_tools
from qgis_mcp.server import ToolError


@pytest.mark.asyncio
async def test_compound_tools_expose_params_object():
    """Regression for #24: compound schemas must carry an object-typed `params`.

    A `**kwargs` signature degenerates into a required string named `kwargs`,
    which makes every parameterised action uncallable.
    """
    mcp = FastMCP("compound-schema-test")
    register_compound_tools(
        mcp,
        _send=AsyncMock(return_value={}),
        _confirm_destructive=AsyncMock(return_value=True),
    )

    tools = await mcp.list_tools()
    assert len(tools) == COMPOUND_TOOL_COUNT
    for tool in tools:
        properties = schema(tool)["properties"]
        assert "kwargs" not in properties, f"{tool.name} still exposes **kwargs"
        assert set(properties) == {"action", "params"}, tool.name
        assert schema(tool).get("required") == ["action"], tool.name
        # params must accept an arbitrary object (nullable, defaulted)
        variants = properties["params"].get("anyOf", [properties["params"]])
        assert any(v.get("type") == "object" for v in variants), tool.name


@pytest.mark.asyncio
async def test_compound_tool_forwards_params_to_send():
    """Parameters passed inside `params` must reach the underlying command."""
    send = AsyncMock(return_value={"expression": "2+3", "result": 5})
    mcp = FastMCP("compound-call-test")
    register_compound_tools(mcp, _send=send, _confirm_destructive=AsyncMock(return_value=True))

    await mcp.call_tool("expression", {"action": "evaluate", "params": {"expression": "2+3"}})
    cmd, params = send.call_args[0][:2]
    assert cmd == "evaluate_expression"
    assert params["expression"] == "2+3"


def test_compound_mode_covers_every_granular_command():
    """Compound mode must reach every plugin command the granular tools expose.

    Compound mode is meant to be a re-packaging of the same surface, not a
    subset - an action missing here means the feature is unreachable for any
    client running with QGIS_MCP_TOOL_MODE=compound.
    """
    src_dir = Path(__file__).resolve().parent.parent / "src" / "qgis_mcp"
    granular_src = (src_dir / "server.py").read_text()
    compound_src = (src_dir / "compound_tools.py").read_text()

    def sent_commands(text):
        return set(re.findall(r'_send\(\s*"([a-z0-9_]+)"', text))

    granular = sent_commands(granular_src)
    compound = sent_commands(compound_src)
    # Commands reached through indirection rather than a literal _send() call.
    compound |= set(re.findall(r'"\w+":\s*"([a-z0-9_]+)"', compound_src.split("def register")[0]))
    compound |= {"validate_expression", "evaluate_expression"}  # chosen via a ternary

    missing = sorted(granular - compound)
    assert not missing, f"commands unreachable in compound mode: {missing}"


@pytest.mark.asyncio
async def test_compound_new_groups_registered():
    """The field/analysis groups and the extended layer/processing actions exist."""
    mcp = FastMCP("compound-groups-test")
    register_compound_tools(
        mcp, _send=AsyncMock(return_value={}), _confirm_destructive=AsyncMock(return_value=True)
    )
    tools = {t.name: t.description for t in await mcp.list_tools()}
    assert {"field", "analysis"} <= set(tools)
    for action in ("export", "add_web", "save_style", "apply_style", "add_join"):
        assert action in tools["layer"], f"layer.{action} undocumented"
    for action in ("execute_batch", "get_providers", "list_models", "run_model"):
        assert action in tools["processing"], f"processing.{action} undocumented"


@pytest.mark.asyncio
async def test_compound_field_and_analysis_dispatch():
    """New actions must forward their params to the right plugin command."""
    send = AsyncMock(return_value={"ok": True})
    mcp = FastMCP("compound-dispatch-test")
    register_compound_tools(mcp, _send=send, _confirm_destructive=AsyncMock(return_value=True))

    # ctx.info() on some actions needs a live request context.
    async with connect(mcp) as client:
        await client.call_tool(
            "field",
            {
                "action": "calculate",
                "params": {"layer_id": "L1", "field_name": "v2", "expression": '"v" * 2'},
            },
        )
        cmd, params = send.call_args[0][:2]
        assert cmd == "field_calculator"
        assert params["expression"] == '"v" * 2'
        assert params["field_type"] == "double"

        await client.call_tool(
            "analysis",
            {
                "action": "zonal_statistics",
                "params": {"polygon_layer": "P", "raster_layer": "R", "stats": [0, 2]},
            },
        )
        cmd, params = send.call_args[0][:2]
        assert cmd == "zonal_statistics"
        assert params["stats"] == [0, 2]
        assert params["band"] == 1

        await client.call_tool(
            "processing", {"action": "run_model", "params": {"model": "model:x"}}
        )
        cmd, params = send.call_args[0][:2]
        assert cmd == "run_model"
        assert params == {"model": "model:x", "parameters": {}}


def test_compound_mode_refuses_multiple_instances():
    """Compound tools cannot select an instance, so the combination must not start.

    Silently routing every compound call to one instance while the config
    advertises several is a wrong-instance write with no error - worse than
    refusing to boot.
    """
    env = {
        **os.environ,
        "QGIS_MCP_TOOL_MODE": "compound",
        "QGIS_MCP_INSTANCES": "a=9876,b=9877",
        "PYTHONPATH": os.path.join(os.path.dirname(__file__), "..", "src"),
    }
    proc = subprocess.run(
        [sys.executable, "-c", "import qgis_mcp.server"],
        env=env,
        capture_output=True,
        text=True,
    )
    assert proc.returncode != 0
    assert "does not support multiple instances" in proc.stderr


def test_compound_mode_allows_single_instance():
    """Single-instance compound mode is unaffected by the guard."""
    env = {
        **os.environ,
        "QGIS_MCP_TOOL_MODE": "compound",
        "QGIS_MCP_INSTANCES": "solo=9876",
        "PYTHONPATH": os.path.join(os.path.dirname(__file__), "..", "src"),
    }
    proc = subprocess.run(
        [sys.executable, "-c", "import qgis_mcp.server"],
        env=env,
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, proc.stderr


@pytest.mark.asyncio
async def test_compound_unknown_action_is_refused():
    """A mistyped action must come back naming itself, not as a masked tool error."""
    mcp = FastMCP("compound-unknown-action-test")
    register_compound_tools(
        mcp, _send=AsyncMock(return_value={}), _confirm_destructive=AsyncMock(return_value=True)
    )
    with pytest.raises(ToolError, match="Unknown system action: nope"):
        await mcp._tool_manager.get_tool("system").fn(ctx=None, action="nope")


@pytest.mark.asyncio
async def test_compound_missing_required_param_names_itself():
    """A bare KeyError reached the client as "'expression'", or masked on mcp >= 2.1."""
    mcp = FastMCP("compound-missing-param-test")
    register_compound_tools(
        mcp, _send=AsyncMock(return_value={}), _confirm_destructive=AsyncMock(return_value=True)
    )
    with pytest.raises(ToolError, match="missing required parameter 'expression'"):
        await mcp._tool_manager.get_tool("expression").fn(ctx=None, action="evaluate", params={})


@pytest.mark.asyncio
async def test_compound_code_execute_script_that_raises_is_a_tool_error():
    mcp = FastMCP("compound-code-error-test")
    failed = {"executed": False, "error": "boom", "traceback": "Traceback ...", "elapsed": 0.1}
    register_compound_tools(
        mcp, _send=AsyncMock(return_value=failed), _confirm_destructive=AsyncMock(return_value=True)
    )
    with pytest.raises(ToolError, match=r"Code failed after 0\.1s: boom"):
        await mcp._tool_manager.get_tool("code").fn(
            ctx=make_ctx(), action="execute", params={"code": "raise"}
        )


@pytest.mark.asyncio
async def test_compound_features_get_refuses_a_limit_above_the_max():
    send = AsyncMock(return_value={})
    mcp = FastMCP("compound-limit-test")
    register_compound_tools(mcp, _send=send, _confirm_destructive=AsyncMock(return_value=True))
    with pytest.raises(ToolError, match="limit 100 exceeds the maximum of 50"):
        await mcp._tool_manager.get_tool("features").fn(
            ctx=None, action="get", params={"layer_id": "L", "limit": 100}
        )
    send.assert_not_awaited()


@pytest.mark.asyncio
async def test_compound_refuses_a_misspelled_param_before_sending():
    """A typo ("expresion") was dropped, returning unfiltered features as the answer."""
    send = AsyncMock(return_value={"features": []})
    mcp = FastMCP("compound-typo-test")
    register_compound_tools(mcp, _send=send, _confirm_destructive=AsyncMock(return_value=True))

    with pytest.raises(ToolError, match=r"unknown parameter\(s\) \['expresion'\]"):
        await mcp._tool_manager.get_tool("features").fn(
            ctx=None, action="get", params={"layer_id": "l", "expresion": "pop > 1e6"}
        )
    send.assert_not_called()


# Placeholder values by parameter name, good enough for every handler to build its
# payload and reach _send - where the unknown-parameter check runs.
_LIST_PARAM = re.compile(
    r"(points|fields|fids|predicates|stats|steps|commands|layer_ids|inputs|outputs|_list"
    r"|layers|features|updates|columns|values|order)$"
)
_NUMBER_PARAM = re.compile(
    r"(timeout|limit|offset|band|dpi|width|height|^x$|^y$|size|classes|method|scale|opacity"
    r"|index|precision|length|rotation|distance|heading|pitch|min_value|max_value|zoom)"
)
# Words the description parser picks up from prose, not parameter names.
_NOT_PARAMS = {"str", "int", "list", "dict", "float", "bool", "extension", "models"}


def _placeholder(name):
    if _LIST_PARAM.search(name):
        return []
    if name in ("parameters", "attributes", "variables"):
        return {}
    if name == "point":
        return [0.0, 0.0]
    if name == "bbox":
        return {"xmin": 0, "ymin": 0, "xmax": 1, "ymax": 1}
    if _NUMBER_PARAM.search(name):
        return 1
    return "x"


@pytest.mark.asyncio
async def test_compound_accepts_every_documented_param():
    """The unknown-parameter check must never refuse a parameter the description lists."""
    send = AsyncMock(return_value={"results": [], "base64_data": "AA", "layers": [], "ok": True})
    mcp = FastMCP("compound-documented-params-test")
    register_compound_tools(mcp, _send=send, _confirm_destructive=AsyncMock(return_value=True))
    ctx = MagicMock(info=AsyncMock(), report_progress=AsyncMock())
    refused, checked = [], 0
    for tool in await mcp.list_tools():
        for line in (tool.description or "").splitlines():
            match = re.match(r"- (\w+):\s*(.*)", line.strip())
            if not match:
                continue
            action, rest = match.groups()
            names = [n for n in re.findall(r"(\w+) \(", rest) if n not in _NOT_PARAMS]
            send.reset_mock()
            try:
                await mcp._tool_manager.get_tool(tool.name).fn(
                    ctx=ctx, action=action, params={n: _placeholder(n) for n in names}
                )
            except ToolError as e:
                if "unknown parameter" in str(e):
                    refused.append(f"{tool.name}.{action}: {e}")
            checked += send.called
    assert refused == []
    assert checked > 100, "most actions must reach _send, or this test checks nothing"


def _hint(tool, camel, snake):
    """A ToolAnnotations hint on mcp 1.x (camelCase) or 2.x (snake_case)."""
    annotations = tool.annotations
    if annotations is None:
        return None
    return (
        getattr(annotations, camel, None)
        if hasattr(annotations, camel)
        else getattr(annotations, snake, None)
    )


@pytest.mark.asyncio
async def test_compound_mutating_groups_are_not_hinted_read_only_or_idempotent():
    """canvas set_extent/set_scale and query sql as_layer change the project; render's
    create_layout/add_* add an item per call. A client auto-approving read-only tools ran them."""
    mcp = FastMCP("compound-annotations-test")
    register_compound_tools(
        mcp, _send=AsyncMock(return_value={}), _confirm_destructive=AsyncMock(return_value=True)
    )
    tools = {tool.name: tool for tool in await mcp.list_tools()}
    for name in ("canvas", "query"):
        assert not _hint(tools[name], "readOnlyHint", "read_only_hint"), name
    assert not _hint(tools["render"], "idempotentHint", "idempotent_hint")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "tool, arguments, message",
    [
        (
            "features",
            {"action": "get", "params": {"layer_id": "l", "limit": "abc"}},
            "'limit' must be an integer",
        ),
        (
            "code",
            {"action": "execute", "params": {"code": "x", "timeout": "abc"}},
            "'timeout' must be an integer",
        ),
        (
            "batch",
            {"action": "execute", "params": {"commands": ["ping"]}},
            "commands[0] must be an object with a string 'type'",
        ),
        (
            "batch",
            {"action": "execute", "params": {"commands": [{"type": ["ping"]}]}},
            "commands[0] must be an object with a string 'type'",
        ),
    ],
)
async def test_compound_bad_param_types_are_named_tool_errors(tool, arguments, message):
    """Granular tools get pydantic's type check; compound ones raised a bare
    TypeError/ValueError, which mcp >= 2.1 masks to "Error executing tool"."""
    send = AsyncMock(return_value={"executed": True})
    mcp = FastMCP("compound-types-test")
    register_compound_tools(mcp, _send=send, _confirm_destructive=AsyncMock(return_value=True))
    async with connect(mcp) as client:
        result = await client.call_tool(tool, arguments)
    assert result.isError if hasattr(result, "isError") else result.is_error
    assert message in result.content[0].text
    send.assert_not_awaited()


@pytest.mark.asyncio
async def test_compound_numeric_strings_are_coerced_like_granular_mode():
    send = AsyncMock(return_value={"features": []})
    mcp = FastMCP("compound-coerce-test")
    register_compound_tools(mcp, _send=send, _confirm_destructive=AsyncMock(return_value=True))
    await mcp._tool_manager.get_tool("features").fn(
        ctx=None, action="get", params={"layer_id": "l", "limit": "20"}
    )
    assert send.call_args[0][1]["limit"] == 20


@pytest.mark.asyncio
async def test_compound_batch_waits_for_its_deadline_commands_like_granular_mode():
    """A fixed 60s made two 55s processing runs time out while QGIS kept working."""
    from qgis_mcp.helpers import batch_timeout

    commands = [
        {"type": "execute_processing", "params": {"algorithm": "a"}},
        {"type": "execute_processing", "params": {"algorithm": "b", "timeout": 300}},
    ]
    send = AsyncMock(return_value=[])
    mcp = FastMCP("compound-batch-timeout-test")
    register_compound_tools(mcp, _send=send, _confirm_destructive=AsyncMock(return_value=True))
    async with connect(mcp) as client:
        await client.call_tool("batch", {"action": "execute", "params": {"commands": commands}})
    assert send.await_args.kwargs["timeout"] == batch_timeout(commands) == 60 + 55 + 300


@pytest.mark.parametrize(
    ("tool", "action", "params", "shown"),
    [
        ("code", "execute", {"code": "danger()"}, "danger()"),
        ("settings", "set", {"key": "qgis/enableMacros", "value": "Always"}, "Always"),
        ("features", "update", {"layer_id": "L1", "updates": [{"fid": 7}]}, '"fid": 7'),
        ("features", "update_geometry", {"layer_id": "L1", "updates": [{"fid": 7}]}, '"fid": 7'),
        (
            "field",
            "calculate",
            {"layer_id": "L1", "field_name": "owner", "expression": "upper(name)"},
            "upper(name)",
        ),
        ("project", "load", {"path": "/tmp/a.qgz"}, "/tmp/a.qgz"),
        ("project", "create", {"path": "/tmp/a.qgz"}, "/tmp/a.qgz"),
        ("project", "restore_checkpoint", {"checkpoint_id": "c1"}, "c1"),
    ],
)
@pytest.mark.asyncio
async def test_declined_action_shows_its_target_and_sends_nothing(tool, action, params, shown):
    """Compound mode asks as the granular tools do, and a refusal stops it (#80, #81)."""
    send = AsyncMock(return_value={})
    confirm = AsyncMock(return_value=False)
    mcp = FastMCP("compound-confirm-test")
    register_compound_tools(mcp, _send=send, _confirm_destructive=confirm)

    await mcp.call_tool(tool, {"action": action, "params": params})
    assert shown in confirm.await_args.args[1]
    send.assert_not_called()
