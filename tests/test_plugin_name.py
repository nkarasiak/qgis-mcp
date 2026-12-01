"""The plugin works under whatever folder name QGIS loaded it from.

QGIS imports a plugin as a top-level package named after its folder and keys
``qgis.utils.plugins`` and ``active_plugins`` by that name. The release zip and
install.py use ``qgis_mcp_plugin``, but a copy unpacked or linked under another
name (a fork, a second checkout side by side) runs under that name, so nothing
may assume ``qgis_mcp_plugin``.
"""

import importlib
import sys
import types
from unittest.mock import MagicMock

import pytest
from conftest import PLUGIN_DIR


@pytest.fixture
def server(plugin_handlers):
    import qgis_mcp_plugin.server as mod

    return mod.QgisMCPServer()


def test_the_name_is_the_package_qgis_loaded():
    """constants is stdlib-only, so it can be loaded under a made-up package name."""
    package = types.ModuleType("renamed_mcp_plugin")
    package.__path__ = [str(PLUGIN_DIR)]
    sys.modules["renamed_mcp_plugin"] = package
    try:
        constants = importlib.import_module("renamed_mcp_plugin.constants")
        assert constants.PLUGIN_PACKAGE == "renamed_mcp_plugin"
    finally:
        for name in [m for m in sys.modules if m.split(".")[0] == "renamed_mcp_plugin"]:
            del sys.modules[name]


def test_the_usual_install_keeps_its_name(plugin_handlers):
    import qgis_mcp_plugin.constants as constants

    assert constants.PLUGIN_PACKAGE == "qgis_mcp_plugin"


def test_reload_refuses_the_plugin_under_its_loaded_name(server, plugin_handlers, monkeypatch):
    reload = MagicMock(return_value=True)
    monkeypatch.setattr(plugin_handlers.system, "PLUGIN_PACKAGE", "renamed_mcp_plugin")
    monkeypatch.setattr(plugin_handlers.system, "active_plugins", ["renamed_mcp_plugin"])
    monkeypatch.setattr(plugin_handlers.system, "reloadPlugin", reload)

    with pytest.raises(plugin_handlers.base.CommandError, match="Cannot reload MCP plugin"):
        server.reload_plugin("renamed_mcp_plugin")
    reload.assert_not_called()


def test_reload_of_another_plugin_named_like_the_default_goes_through(
    server, plugin_handlers, monkeypatch
):
    """Under another name, "qgis_mcp_plugin" is some other plugin and may be reloaded."""
    reload = MagicMock(return_value=True)
    monkeypatch.setattr(plugin_handlers.system, "PLUGIN_PACKAGE", "renamed_mcp_plugin")
    monkeypatch.setattr(plugin_handlers.system, "active_plugins", ["qgis_mcp_plugin"])
    monkeypatch.setattr(plugin_handlers.system, "reloadPlugin", reload)

    assert server.reload_plugin("qgis_mcp_plugin") == {"reloaded": "qgis_mcp_plugin", "ok": True}
    reload.assert_called_once_with("qgis_mcp_plugin")


def test_exported_session_finds_the_plugin_under_its_loaded_name(
    server, plugin_handlers, monkeypatch
):
    monkeypatch.setattr(plugin_handlers.session, "PLUGIN_PACKAGE", "renamed_mcp_plugin")
    server._record("set_project_variable", {"key": "k", "value": "v"})
    script = server.export_session()["script"]

    assert 'plugins["renamed_mcp_plugin"].server' in script
    assert "qgis_mcp_plugin" not in script

    sent = []
    replayer = MagicMock(_dispatch=lambda c: sent.append(c) or {"status": "success", "result": {}})
    monkeypatch.setattr(
        sys.modules["qgis.utils"], "plugins", {"renamed_mcp_plugin": MagicMock(server=replayer)}
    )
    exec(compile(script, "replay.py", "exec"), {})

    assert sent == [{"type": "set_project_variable", "params": {"key": "k", "value": "v"}}]
