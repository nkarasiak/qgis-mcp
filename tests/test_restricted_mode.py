"""Restricted mode (QGIS_MCP_MODE=restricted): the plugin refuses, the server hides.

The plugin is the source of truth, since a direct socket client never goes through
the MCP server; the server only drops the tools the plugin would refuse, so the
model is not shown them. Both read the same environment variables with the same
rules, which these tests run side by side.
"""

import ast
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_wire import wire

import qgis_mcp.server as srv
from qgis_mcp import protocol

SERVER_SRC = Path(__file__).resolve().parents[1] / "src" / "qgis_mcp" / "server.py"
MODE_VARS = ("QGIS_MCP_MODE", "QGIS_MCP_ALLOW", "QGIS_MCP_DENY")


@pytest.fixture(autouse=True)
def full_mode(monkeypatch):
    for name in MODE_VARS:
        monkeypatch.delenv(name, raising=False)


# ---------------------------------------------------------------------------
# The rules, on both sides
# ---------------------------------------------------------------------------

KNOWN = frozenset(wire.READ_ONLY_COMMANDS | {"execute_code", "add_web_layer", "batch"})

CASES = [
    ({}, None),
    ({"QGIS_MCP_MODE": ""}, None),
    ({"QGIS_MCP_MODE": "Full"}, None),
    ({"QGIS_MCP_MODE": "full", "QGIS_MCP_DENY": "ping"}, None),
    ({"QGIS_MCP_MODE": "restricted"}, wire.READ_ONLY_COMMANDS),
    ({"QGIS_MCP_MODE": " Restricted "}, wire.READ_ONLY_COMMANDS),
    (
        {"QGIS_MCP_MODE": "restricted", "QGIS_MCP_ALLOW": " add_web_layer , ,batch"},
        wire.READ_ONLY_COMMANDS | {"add_web_layer", "batch"},
    ),
    (
        {"QGIS_MCP_MODE": "restricted", "QGIS_MCP_DENY": "get_setting,list_connections"},
        wire.READ_ONLY_COMMANDS - {"get_setting", "list_connections"},
    ),
    (
        {"QGIS_MCP_MODE": "restricted", "QGIS_MCP_ALLOW": "batch", "QGIS_MCP_DENY": "batch"},
        wire.READ_ONLY_COMMANDS,
    ),
    (
        {"QGIS_MCP_MODE": "restricted", "QGIS_MCP_ALLOW": "*", "QGIS_MCP_DENY": "execute_code"},
        KNOWN - {"execute_code"},
    ),
]


@pytest.mark.parametrize("side", [wire, protocol], ids=["plugin", "server"])
@pytest.mark.parametrize(("environ", "expected"), CASES)
def test_the_allowed_commands(side, environ, expected):
    assert side.restricted_commands(environ, known=KNOWN) == expected


@pytest.mark.parametrize("side", [wire, protocol], ids=["plugin", "server"])
@pytest.mark.parametrize(
    "environ",
    [
        {"QGIS_MCP_MODE": "readonly"},
        {"QGIS_MCP_MODE": "restricted", "QGIS_MCP_DENY": "executecode"},
        {"QGIS_MCP_MODE": "restricted", "QGIS_MCP_ALLOW": "no_such_command"},
    ],
)
def test_a_misspelt_setting_is_an_error_not_a_guess(side, environ):
    with pytest.raises(ValueError):
        side.restricted_commands(environ, known=KNOWN)


def test_both_sides_share_the_read_only_set():
    assert wire.READ_ONLY_COMMANDS == protocol.READ_ONLY_COMMANDS
    assert wire.ALL_COMMANDS == protocol.ALL_COMMANDS
    assert wire.FULL_MODES == protocol.FULL_MODES


def test_read_only_is_a_subset_of_what_the_journal_leaves_out():
    assert wire.READ_ONLY_COMMANDS < wire.UNRECORDED_COMMANDS


# ---------------------------------------------------------------------------
# Plugin: _dispatch is where it is enforced
# ---------------------------------------------------------------------------


@pytest.fixture
def plugin(plugin_handlers):
    import qgis_mcp_plugin.server as mod

    return mod


@pytest.fixture
def server(plugin):
    return plugin.QgisMCPServer()


def _restrict(monkeypatch, **extra):
    monkeypatch.setenv("QGIS_MCP_MODE", "restricted")
    for name, value in extra.items():
        monkeypatch.setenv(name, value)


def test_off_changes_nothing(server):
    assert (
        server._dispatch({"type": "set_project_variable", "params": {"key": "k", "value": "v"}})[
            "status"
        ]
        == "success"
    )


def test_a_read_only_command_runs(server, monkeypatch):
    _restrict(monkeypatch)

    assert server._dispatch({"type": "ping"}) == {"status": "success", "result": {"pong": True}}


def test_a_refused_command_never_reaches_its_handler(server, monkeypatch):
    _restrict(monkeypatch)
    called = []
    server.set_project_variable = lambda **kw: called.append(kw)

    response = server._dispatch(
        {"type": "set_project_variable", "params": {"key": "k", "value": "v"}}
    )

    assert response["status"] == "error"
    assert "not available in restricted mode" in response["message"]
    assert called == [] and len(server._journal) == 0


def test_unknown_and_refused_commands_get_the_same_answer(server, monkeypatch):
    """Neither the command's existence nor its parameters leak past the refusal."""
    _restrict(monkeypatch)

    known = server._dispatch({"type": "execute_code", "params": {"nonsense": 1}})
    unknown = server._dispatch({"type": "no_such_command"})
    odd = server._dispatch({"type": ["not", "a", "string"]})

    for response in (known, unknown, odd):
        assert response["status"] == "error"
        assert "not available in restricted mode" in response["message"]
    assert known["message"].replace("execute_code", "X") == unknown["message"].replace(
        "no_such_command", "X"
    )


def test_allow_and_deny_adjust_the_preset(server, monkeypatch):
    _restrict(monkeypatch, QGIS_MCP_ALLOW="set_project_variable", QGIS_MCP_DENY="ping")

    assert server._dispatch({"type": "ping"})["status"] == "error"
    assert (
        server._dispatch({"type": "set_project_variable", "params": {"key": "k", "value": "v"}})[
            "status"
        ]
        == "success"
    )


def test_allow_all_then_deny_refuses_only_what_is_named(server, monkeypatch):
    _restrict(monkeypatch, QGIS_MCP_ALLOW="*", QGIS_MCP_DENY="execute_code")

    assert server._dispatch({"type": "execute_code", "params": {"code": "1"}})["status"] == "error"
    assert (
        server._dispatch({"type": "set_project_variable", "params": {"key": "k", "value": "v"}})[
            "status"
        ]
        == "success"
    )


def test_each_batch_entry_is_checked(server, monkeypatch):
    _restrict(monkeypatch, QGIS_MCP_ALLOW="batch")

    response = server._dispatch(
        {
            "type": "batch",
            "params": {
                "commands": [
                    {"type": "ping"},
                    {"type": "set_project_variable", "params": {"key": "k", "value": "v"}},
                ]
            },
        }
    )

    first, second = response["result"]
    assert first["status"] == "success"
    assert second["status"] == "error" and "restricted mode" in second["message"]


def test_batch_itself_is_refused_by_default(server, monkeypatch):
    _restrict(monkeypatch)

    assert server._dispatch({"type": "batch", "params": {"commands": []}})["status"] == "error"


def test_a_bad_setting_after_start_refuses_everything(server, monkeypatch):
    _restrict(monkeypatch, QGIS_MCP_DENY="pingg")

    assert server._dispatch({"type": "ping"})["status"] == "error"


@pytest.mark.parametrize(
    "extra",
    [{"QGIS_MCP_MODE": "readonly"}, {"QGIS_MCP_MODE": "restricted", "QGIS_MCP_DENY": "pingg"}],
)
def test_start_refuses_a_bad_setting(plugin, monkeypatch, extra):
    for name, value in extra.items():
        monkeypatch.setenv(name, value)
    server = plugin.QgisMCPServer(host="127.0.0.1", port=0)

    assert server.start() is False
    assert server.start_error.startswith("Restricted mode:")


def test_start_accepts_a_good_setting(plugin, monkeypatch):
    _restrict(monkeypatch, QGIS_MCP_DENY="get_setting")
    server = plugin.QgisMCPServer(host="127.0.0.1", port=0)
    try:
        assert server.start() is True, server.start_error
    finally:
        server.stop()


def test_diagnose_reports_the_mode(server, monkeypatch):
    def detail():
        checks = server._dispatch({"type": "diagnose"})["result"]["checks"]
        return next(c["detail"] for c in checks if c["name"] == "restricted_mode")

    assert detail() == {"mode": "full"}
    _restrict(monkeypatch, QGIS_MCP_DENY="get_setting")
    report = detail()
    assert report["mode"] == "restricted"
    assert "get_setting" not in report["allowed"] and "ping" in report["allowed"]


# ---------------------------------------------------------------------------
# Server: drops what the plugin would refuse
# ---------------------------------------------------------------------------


def _fake_server(*names):
    return SimpleNamespace(_tool_manager=SimpleNamespace(_tools=dict.fromkeys(names)))


def test_the_server_drops_refused_tools():
    fake = _fake_server(
        "ping", "render_map", "list_qgis_instances", "execute_code", "batch_commands"
    )

    allowed = srv.restrict_tools(fake, "granular", {"QGIS_MCP_MODE": "restricted"})

    assert "ping" in allowed
    # render_map can write a file (its path parameter), so it is not read-only.
    assert set(fake._tool_manager._tools) == {"ping", "list_qgis_instances"}


def test_the_server_maps_tool_names_to_commands():
    fake = _fake_server("ping", "render_map", "batch_commands")
    environ = {"QGIS_MCP_MODE": "restricted", "QGIS_MCP_ALLOW": "render_map_base64"}

    srv.restrict_tools(fake, "granular", environ)

    assert set(fake._tool_manager._tools) == {"ping", "render_map"}


def test_the_server_off_keeps_every_tool():
    fake = _fake_server("ping", "execute_code")

    assert srv.restrict_tools(fake, "compound", {}) is None
    assert set(fake._tool_manager._tools) == {"ping", "execute_code"}


@pytest.mark.parametrize(
    ("environ", "tool_mode"),
    [
        ({"QGIS_MCP_MODE": "restricted"}, "compound"),
        ({"QGIS_MCP_MODE": "readonly"}, "granular"),
        ({"QGIS_MCP_MODE": "restricted", "QGIS_MCP_DENY": "pingg"}, "granular"),
    ],
)
def test_the_server_refuses_to_start_on_what_it_cannot_honour(environ, tool_mode):
    with pytest.raises(SystemExit):
        srv.restrict_tools(_fake_server("ping"), tool_mode, environ)


def _commands_sent_by_each_tool():
    commands = {}
    for node in ast.parse(SERVER_SRC.read_text()).body:
        if not isinstance(node, ast.AsyncFunctionDef):
            continue
        if not any(
            isinstance(d, ast.Call) and getattr(d.func, "attr", None) == "tool"
            for d in node.decorator_list
        ):
            continue
        commands[node.name] = {
            call.args[0].value
            for call in ast.walk(node)
            if getattr(getattr(call, "func", None), "id", None) in ("_send", "_send_sync")
            and call.args
        }
    return commands


def test_tool_commands_matches_what_each_tool_sends():
    """Every tool sends its own name, except those TOOL_COMMANDS lists."""
    for tool, sent in _commands_sent_by_each_tool().items():
        expected = srv.TOOL_COMMANDS.get(tool, tool)
        assert sent == (set() if expected is None else {expected}), tool


def _import_server(**environ):
    env = {
        **{k: v for k, v in os.environ.items() if k not in MODE_VARS},
        **environ,
        "PYTHONPATH": str(SERVER_SRC.parents[1]),
    }
    code = "import qgis_mcp.server as s; print(' '.join(sorted(s.mcp._tool_manager._tools)))"
    proc = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True)
    return proc


def test_restricted_server_shows_only_the_read_only_tools():
    proc = _import_server(QGIS_MCP_MODE="restricted")
    assert proc.returncode == 0, proc.stderr
    tools = set(proc.stdout.split())

    sent = _commands_sent_by_each_tool()
    expected = {t for t, cmds in sent.items() if cmds <= wire.READ_ONLY_COMMANDS}
    assert tools == expected
    assert "list_qgis_instances" in tools and "execute_code" not in tools


def test_restricted_server_refuses_compound_mode():
    proc = _import_server(QGIS_MCP_MODE="restricted", QGIS_MCP_TOOL_MODE="compound")
    assert proc.returncode != 0
    assert "QGIS_MCP_TOOL_MODE=granular" in proc.stderr
