"""Autostart waits for QGIS to finish launching, against a stubbed qgis."""

from unittest.mock import MagicMock

import pytest


@pytest.fixture
def qgis(plugin_handlers, monkeypatch):
    """The plugin on a fake QGIS whose launch state the test sets."""
    import qgis_mcp_plugin.plugin as module

    class Qgis:
        loop_level = 0
        modal = None
        frozen = False
        starts = 0

        def plugin(self, window_visible):
            iface = MagicMock()
            iface.mainWindow.return_value.isVisible.return_value = window_visible
            iface.mapCanvas.return_value.isFrozen.side_effect = lambda: self.frozen
            plugin = module.QgisMCPPlugin(iface)
            plugin.action = MagicMock()

            def toggle_server(checked):
                self.starts += 1
                plugin.server = MagicMock()

            plugin.toggle_server = toggle_server
            return plugin

    state = Qgis()
    thread, app = MagicMock(), MagicMock()
    thread.currentThread.return_value.loopLevel.side_effect = lambda: state.loop_level
    app.activeModalWidget.side_effect = lambda: state.modal
    monkeypatch.setattr(module, "QThread", thread)
    monkeypatch.setattr(module, "QApplication", app)
    monkeypatch.setattr(module, "QTimer", MagicMock())
    return state


def test_autostart_waits_for_the_main_event_loop(qgis):
    """QGIS sets up the project after loading plugins, dropping a client's work."""
    plugin = qgis.plugin(window_visible=False)
    plugin._autostart()
    timer = plugin._launch_timer
    timer.timeout.connect.assert_called_once_with(plugin._start_once_launched)

    plugin._start_once_launched()  # a timer firing while the project loads
    assert qgis.starts == 0

    qgis.loop_level = 1
    plugin._start_once_launched()
    assert qgis.starts == 1
    timer.stop.assert_called_once_with()


@pytest.mark.parametrize("loop_level", [1, 2])
def test_event_loops_of_the_project_load_are_not_the_main_one(qgis, loop_level):
    """Waiting for a WMS server runs one without a dialog, and dialogs can nest."""
    plugin = qgis.plugin(window_visible=False)
    plugin._autostart()
    qgis.loop_level, qgis.frozen = loop_level, True
    plugin._start_once_launched()
    assert qgis.starts == 0

    qgis.loop_level, qgis.frozen = 1, False
    plugin._start_once_launched()
    assert qgis.starts == 1


def test_autostart_waits_for_an_open_dialog(qgis):
    """Another plugin can open one before QGIS loads the project."""
    plugin = qgis.plugin(window_visible=False)
    plugin._autostart()
    qgis.loop_level, qgis.modal = 1, MagicMock()
    plugin._start_once_launched()
    assert qgis.starts == 0

    qgis.modal = None
    plugin._start_once_launched()
    assert qgis.starts == 1


def test_autostart_is_immediate_once_qgis_is_running(qgis):
    """Enabled from the plugin manager, or reloaded."""
    plugin = qgis.plugin(window_visible=True)
    plugin._autostart()
    assert qgis.starts == 1
    assert plugin._launch_timer is None


def test_launch_does_not_start_a_second_server(qgis):
    """The setup dialog can start the server while autostart still waits."""
    plugin = qgis.plugin(window_visible=False)
    plugin._autostart()
    plugin._start_server()
    qgis.loop_level = 1
    plugin._start_once_launched()
    assert qgis.starts == 1
    assert plugin._launch_timer is None


def test_unloading_while_waiting_cancels_the_autostart(qgis):
    plugin = qgis.plugin(window_visible=False)
    plugin._autostart()
    timer = plugin._launch_timer
    plugin.unload()
    timer.stop.assert_called_once_with()
    assert plugin._launch_timer is None
