"""Read caps: QGIS_MCP_MAX_ROWS and QGIS_MCP_MAX_IMAGE_SIDE bound what one call returns.

Enforced in the plugin's _dispatch, so they hold for any client and inside a batch.
Off unless set.
"""

import pytest
from test_wire import wire

CAPS_VARS = ("QGIS_MCP_MAX_ROWS", "QGIS_MCP_MAX_IMAGE_SIDE")


# ---------------------------------------------------------------------------
# The rules (wire.py, no QGIS)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("environ", "expected"),
    [
        ({}, (None, None)),
        ({"QGIS_MCP_MAX_ROWS": " 100 "}, (100, None)),
        ({"QGIS_MCP_MAX_IMAGE_SIDE": "1600"}, (None, 1600)),
        ({"QGIS_MCP_MAX_ROWS": "", "QGIS_MCP_MAX_IMAGE_SIDE": ""}, (None, None)),
    ],
)
def test_caps_come_from_the_environment(environ, expected):
    assert wire.read_caps(environ) == expected


@pytest.mark.parametrize("value", ["0", "-5", "ten", "1.5"])
@pytest.mark.parametrize("name", CAPS_VARS)
def test_a_bad_cap_is_an_error_not_no_cap(name, value):
    with pytest.raises(ValueError, match=name):
        wire.read_caps({name: value})


ROWS = (100, None)


@pytest.mark.parametrize("limit", [0, 1, 100])
def test_a_limit_within_the_cap_passes(limit):
    params = {"limit": limit}
    assert wire.read_cap_refusal("get_layer_features", params, {"limit": 10}, ROWS) is None
    assert params == {"limit": limit}


@pytest.mark.parametrize("limit", [101, -1, "50", 2.0, True, None])
def test_a_limit_outside_the_cap_is_refused(limit):
    refusal = wire.read_cap_refusal("get_unique_values", {"limit": limit}, {"limit": 1000}, ROWS)
    assert "QGIS_MCP_MAX_ROWS" in refusal and "0 to 100" in refusal


def test_a_left_out_limit_above_the_cap_takes_the_cap():
    params = {"layer_id": "l", "field": "f"}
    assert wire.read_cap_refusal("get_unique_values", params, {"limit": 1000}, ROWS) is None
    assert params["limit"] == 100


def test_a_left_out_limit_within_the_cap_is_left_alone():
    params = {"layer_id": "l"}
    assert wire.read_cap_refusal("get_layer_features", params, {"limit": 10}, ROWS) is None
    assert "limit" not in params


@pytest.mark.parametrize("command", sorted(wire.ROW_LIMITED_COMMANDS))
def test_every_row_limited_command_is_capped(command):
    assert wire.read_cap_refusal(command, {"limit": 101}, {}, ROWS) is not None


def test_other_commands_are_not_touched():
    params = {"limit": 10_000, "width": 10_000}
    assert wire.read_cap_refusal("get_layers", params, {}, (1, 1)) is None
    assert params == {"limit": 10_000, "width": 10_000}


def test_no_cap_no_check():
    assert wire.read_cap_refusal("get_unique_values", {"limit": -1}, {}, (None, None)) is None


IMAGE = (None, 640)


def test_image_sides_are_capped():
    defaults = {"width": 800, "height": 600}
    assert (
        wire.read_cap_refusal("render_map_base64", {"width": 640, "height": 480}, defaults, IMAGE)
        is None
    )
    refusal = wire.read_cap_refusal("render_map_base64", {"width": 641}, defaults, IMAGE)
    assert "width" in refusal and "QGIS_MCP_MAX_IMAGE_SIDE" in refusal
    assert wire.read_cap_refusal("render_map_base64", {"height": 0}, defaults, IMAGE) is not None


def test_left_out_image_sides_above_the_cap_take_the_cap():
    params = {}
    assert (
        wire.read_cap_refusal("render_map_base64", params, {"width": 800, "height": 600}, IMAGE)
        is None
    )
    assert params == {"width": 640}


def test_the_row_limited_commands_take_a_limit(plugin_handlers):
    """Each listed command really has a `limit`, and each sized one width and height."""
    import inspect

    import qgis_mcp_plugin.server as mod

    server = mod.QgisMCPServer()
    for command in wire.ROW_LIMITED_COMMANDS:
        assert "limit" in inspect.signature(getattr(server, command)).parameters, command
    for command in wire.IMAGE_SIZED_COMMANDS:
        assert {"width", "height"} <= set(inspect.signature(getattr(server, command)).parameters)


# ---------------------------------------------------------------------------
# The plugin: start() reads them, _dispatch applies them
# ---------------------------------------------------------------------------


@pytest.fixture
def plugin(plugin_handlers, monkeypatch):
    for name in CAPS_VARS:
        monkeypatch.delenv(name, raising=False)
    import qgis_mcp_plugin.server as mod

    return mod


def _started(plugin, monkeypatch, **environ):
    for name, value in environ.items():
        monkeypatch.setenv(name, value)
    server = plugin.QgisMCPServer(host="127.0.0.1", port=0)
    assert server.start() is True, server.start_error
    server.stop()
    return server


def _fake_unique_values(server):
    calls = []

    def get_unique_values(layer_id, field, limit=1000, **kwargs):
        calls.append(limit)
        return {"values": [], "limit": limit}

    server.get_unique_values = get_unique_values
    server._signatures.pop("get_unique_values", None)
    return calls


def test_start_refuses_a_bad_cap(plugin, monkeypatch):
    monkeypatch.setenv("QGIS_MCP_MAX_ROWS", "lots")
    server = plugin.QgisMCPServer(host="127.0.0.1", port=0)

    assert server.start() is False
    assert "QGIS_MCP_MAX_ROWS" in server.start_error


def test_off_by_default(plugin, monkeypatch):
    server = _started(plugin, monkeypatch)
    calls = _fake_unique_values(server)

    response = server._dispatch(
        {"type": "get_unique_values", "params": {"layer_id": "l", "field": "f"}}
    )

    assert response["status"] == "success" and calls == [1000]


def test_dispatch_fills_in_and_refuses(plugin, monkeypatch):
    server = _started(plugin, monkeypatch, QGIS_MCP_MAX_ROWS="100")
    calls = _fake_unique_values(server)

    filled = server._dispatch(
        {"type": "get_unique_values", "params": {"layer_id": "l", "field": "f"}}
    )
    refused = server._dispatch(
        {"type": "get_unique_values", "params": {"layer_id": "l", "field": "f", "limit": -1}}
    )

    assert filled["status"] == "success" and calls == [100]
    assert refused["status"] == "error" and "QGIS_MCP_MAX_ROWS" in refused["message"]
    assert calls == [100], "the refused call never reached the handler"


def test_batch_entries_are_capped(plugin, monkeypatch):
    server = _started(plugin, monkeypatch, QGIS_MCP_MAX_ROWS="100")
    calls = _fake_unique_values(server)

    response = server._dispatch(
        {
            "type": "batch",
            "params": {
                "commands": [
                    {
                        "type": "get_unique_values",
                        "params": {"layer_id": "l", "field": "f", "limit": 5},
                    },
                    {
                        "type": "get_unique_values",
                        "params": {"layer_id": "l", "field": "f", "limit": 500},
                    },
                ]
            },
        }
    )

    first, second = response["result"]
    assert first["status"] == "success" and second["status"] == "error"
    assert calls == [5]


def test_diagnose_reports_the_caps(plugin, monkeypatch):
    def caps(server):
        checks = server._dispatch({"type": "diagnose"})["result"]["checks"]
        return [c["detail"] for c in checks if c["name"] == "read_caps"]

    assert caps(_started(plugin, monkeypatch)) == []
    assert caps(_started(plugin, monkeypatch, QGIS_MCP_MAX_IMAGE_SIDE="1600")) == [
        {"max_rows": None, "max_image_side": 1600}
    ]


def test_the_image_ceiling_is_always_on_and_a_read_cap_only_lowers_it():
    assert wire.image_side_limit((None, None)) == wire.HARD_MAX_IMAGE_SIDE
    assert wire.image_side_limit((None, 1024)) == 1024
    assert wire.image_side_limit((None, 50000)) == wire.HARD_MAX_IMAGE_SIDE


def test_image_size_refusal_names_what_set_the_limit():
    assert wire.image_size_refusal("x", 8192, 8192, 8192) is None
    assert "ceiling" in wire.image_size_refusal("x", 8193, 1, 8192)
    assert "QGIS_MCP_MAX_IMAGE_SIDE" in wire.image_size_refusal(
        "x", 1, 2000, 1024, "Pass a lower dpi."
    )
