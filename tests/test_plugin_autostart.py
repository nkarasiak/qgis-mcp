"""Autostart waits for QGIS to finish launching, against a stubbed qgis."""

from unittest.mock import MagicMock

import pytest


class _Signal:
    def __init__(self):
        self.slots = []

    def connect(self, slot):
        self.slots.append(slot)

    def disconnect(self, slot):
        self.slots.remove(slot)

    def emit(self):
        for slot in list(self.slots):
            slot()


@pytest.fixture
def make_plugin(plugin_handlers):
    from qgis_mcp_plugin.plugin import QgisMCPPlugin

    def make(window_visible):
        iface = MagicMock()
        iface.mainWindow.return_value.isVisible.return_value = window_visible
        iface.initializationCompleted = _Signal()
        plugin = QgisMCPPlugin(iface)
        plugin.action = MagicMock()
        plugin.starts = 0

        def toggle_server(checked):
            plugin.starts += 1
            plugin.server = MagicMock()

        plugin.toggle_server = toggle_server
        return plugin

    return make


def test_autostart_waits_for_qgis_to_finish_launching(make_plugin):
    """QGIS replaces the project after loading plugins, dropping a client's work."""
    plugin = make_plugin(window_visible=False)
    plugin._autostart()
    assert plugin.starts == 0

    plugin.iface.initializationCompleted.emit()
    assert plugin.starts == 1
    assert plugin.iface.initializationCompleted.slots == []


def test_autostart_is_immediate_once_qgis_is_running(make_plugin):
    """Enabled or reloaded later, the plugin would wait for a signal that never comes."""
    plugin = make_plugin(window_visible=True)
    plugin._autostart()
    assert plugin.starts == 1
    assert plugin.iface.initializationCompleted.slots == []


def test_launch_does_not_start_a_second_server(make_plugin):
    """The setup dialog can start the server while the launch is still going on."""
    plugin = make_plugin(window_visible=False)
    plugin._autostart()
    plugin._start_server()
    plugin.iface.initializationCompleted.emit()
    assert plugin.starts == 1


def test_unloading_while_waiting_cancels_the_autostart(make_plugin):
    plugin = make_plugin(window_visible=False)
    plugin._autostart()
    plugin.unload()
    plugin.iface.initializationCompleted.emit()
    assert plugin.starts == 0
