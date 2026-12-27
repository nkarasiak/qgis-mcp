"""The session journal, its export as a script, checkpoints and background jobs.

Against a stubbed qgis: what is checked here is the plugin's bookkeeping - what gets
journaled, what a restore rewinds, what a finished job reports - not QGIS itself.
"""

import ast
import sys
from unittest.mock import MagicMock

import pytest


@pytest.fixture
def server(plugin_handlers):
    import qgis_mcp_plugin.server as mod

    return mod.QgisMCPServer()


def _commands(server):
    return [entry["command"] for entry in server._journal]


def test_mutating_commands_are_journaled_and_read_only_ones_are_not(server):
    assert server._dispatch({"type": "ping"})["status"] == "success"
    response = server._dispatch(
        {"type": "set_project_variable", "params": {"key": "k", "value": "v"}}
    )

    assert response["status"] == "success"
    assert _commands(server) == ["set_project_variable"]
    assert server._journal[0]["params"] == {"key": "k", "value": "v"}


def test_failed_commands_and_scripts_that_raised_are_not_journaled(server, plugin_handlers):
    def refuse(key, value, **kwargs):
        raise plugin_handlers.processing.CommandError("no")

    server.set_project_variable = refuse
    server._dispatch({"type": "set_project_variable", "params": {"key": "k", "value": "v"}})
    server._dispatch({"type": "execute_code", "params": {"code": "raise ValueError('x')"}})
    server._dispatch({"type": "execute_code", "params": {"code": "x = 1"}})

    assert _commands(server) == ["execute_code"]
    assert server._journal[0]["params"] == {"code": "x = 1"}


def test_journal_keeps_the_parameters_as_sent_not_as_the_handler_left_them(server):
    def rewrite(key, value, **kwargs):
        value["path"] = object()  # what runAndLoadResults does to its outputs
        return {}

    server.set_project_variable = rewrite
    server._dispatch(
        {"type": "set_project_variable", "params": {"key": "k", "value": {"path": "/o"}}}
    )

    assert server._journal[0]["params"]["value"] == {"path": "/o"}


def test_batch_journals_each_command_not_the_batch(server):
    command = {"type": "set_project_variable", "params": {"key": "k", "value": "v"}}
    server._dispatch({"type": "batch", "params": {"commands": [command, command]}})

    assert _commands(server) == ["set_project_variable", "set_project_variable"]


def test_exported_script_is_valid_python_replaying_each_command(server):
    code = "for layer in QgsProject.instance().mapLayers().values():\n    print('\\d', layer)"
    server._record("execute_code", {"code": code})
    server._record("add_vector_layer", {"path": "/data/roads.gpkg"}, [("roads_1", "roads")])
    server._record("set_layer_style", {"layer_id": "roads_1", "style": "single"})

    script = server.export_session()["script"]

    compile(script, "replay.py", "exec")
    assert f"code=r'''{code}'''" in script  # as written, not as an escaped repr
    assert "_creates=[('roads_1', 'roads')]" in script
    assert "mcp('set_layer_style', layer_id='roads_1', style='single')" in script


def test_replay_points_at_the_layout_items_of_its_own_run(server, monkeypatch):
    """#90: a scale bar linked to a map by uuid named the recorded map on replay."""
    server._record(
        "create_cartography_layout",
        {"layout_name": "L"},
        items=server._item_uuids({"items": {"map": "{old-map}", "legend": "{old-legend}"}}),
    )
    server._record(
        "add_layout_map", {"layout_name": "L"}, items=server._item_uuids({"uuid": "{old-2}"})
    )
    server._record("add_layout_scalebar", {"layout_name": "L", "map_item_id": "{old-map}"})
    server._record("add_layout_legend", {"layout_name": "L", "map_item_id": "{old-2}"})
    script = server.export_session()["script"]

    results = {
        "create_cartography_layout": {"items": {"map": "{new-map}", "legend": "{new-legend}"}},
        "add_layout_map": {"uuid": "{new-2}"},
    }
    sent = {}

    def dispatch(message):
        sent[message["type"]] = message["params"]
        return {"status": "success", "result": results.get(message["type"], {})}

    replayer = MagicMock(_dispatch=dispatch, _item_uuids=server._item_uuids)
    monkeypatch.setattr(
        sys.modules["qgis.utils"], "plugins", {"qgis_mcp_plugin": MagicMock(server=replayer)}
    )
    exec(compile(script, "replay.py", "exec"), {})

    assert sent["add_layout_scalebar"]["map_item_id"] == "{new-map}"
    assert sent["add_layout_legend"]["map_item_id"] == "{new-2}"


def test_exported_script_replays_through_dispatch_and_remaps_layer_ids(server, monkeypatch):
    server._record("add_vector_layer", {"path": "/r.gpkg"}, [("old_id", "roads")])
    server._record("zoom_to_layer", {"layer_id": "old_id"})
    script = server.export_session()["script"]

    class Layer:
        def __init__(self, lid, name):
            self._id, self._name = lid, name

        def id(self):
            return self._id

        def name(self):
            return self._name

    layers = {}
    project = MagicMock()
    project.mapLayers.side_effect = lambda: dict(layers)
    project.mapLayer.side_effect = layers.get
    sent = []

    def dispatch(command):
        sent.append(command)
        if command["type"] == "add_vector_layer":
            layers["new_id"] = Layer("new_id", "roads")
        return {"status": "success", "result": {}}

    replayer = MagicMock(_dispatch=dispatch)
    monkeypatch.setattr(
        sys.modules["qgis.utils"], "plugins", {"qgis_mcp_plugin": MagicMock(server=replayer)}
    )
    monkeypatch.setattr(sys.modules["qgis.core"].QgsProject, "instance", lambda: project)

    exec(compile(script, "replay.py", "exec"), {})

    assert sent[1] == {"type": "zoom_to_layer", "params": {"layer_id": "new_id"}}


def test_export_writes_to_a_path_and_clear_starts_over(server, tmp_path):
    server._record("set_project_variable", {"key": "k", "value": "v"})
    path = tmp_path / "session.py"

    response = server.export_session(path=str(path), clear=True)

    assert response == {"command_count": 1, "path": str(path)}
    assert "set_project_variable" in path.read_text(encoding="utf-8")
    assert list(server._journal) == []


def test_restoring_a_checkpoint_rewinds_the_journal(server):
    server.iface = MagicMock()
    server._record("set_project_variable", {"key": "a", "value": 1})
    checkpoint = server.create_checkpoint(name="before")
    server._record("set_project_variable", {"key": "b", "value": 2})

    server.restore_checkpoint(checkpoint["id"])

    assert [e["params"]["key"] for e in server._journal] == ["a"]
    assert server.list_checkpoints()["checkpoints"][0]["name"] == "before"
    server.stop()


def test_restoring_an_older_then_a_newer_checkpoint_keeps_the_newer_journal(server):
    server.iface = MagicMock()
    server._record("set_project_variable", {"key": "a", "value": 1})
    older = server.create_checkpoint()
    server._record("set_project_variable", {"key": "b", "value": 2})
    newer = server.create_checkpoint()

    server.restore_checkpoint(older["id"])
    server.restore_checkpoint(newer["id"])

    assert [e["params"]["key"] for e in server._journal] == ["a", "b"]
    server.stop()


def test_a_cleared_journal_stays_cleared_through_a_restore(server):
    server.iface = MagicMock()
    server._record("set_project_variable", {"key": "a", "value": 1})
    checkpoint = server.create_checkpoint()
    server.export_session(clear=True)

    server.restore_checkpoint(checkpoint["id"])

    assert list(server._journal) == []
    server.stop()


def _project_at(plugin_handlers, monkeypatch, file_name, layers=None):
    project = MagicMock()
    project.fileName.return_value = file_name
    project.isDirty.return_value = False
    project.mapLayers.return_value = layers or {}
    for module in (plugin_handlers.session, plugin_handlers.project):
        monkeypatch.setattr(module.QgsProject, "instance", lambda: project)
    return project


def test_a_failed_restore_keeps_the_project_file_name(server, plugin_handlers, monkeypatch):
    server.iface = MagicMock()
    project = _project_at(plugin_handlers, monkeypatch, "/work/city.qgz")
    checkpoint = server.create_checkpoint()
    monkeypatch.setattr(server, "_read_project", lambda path: (False, []))
    project.setFileName.reset_mock()

    with pytest.raises(plugin_handlers.session.CommandError):
        server.restore_checkpoint(checkpoint["id"])

    project.setFileName.assert_called_with("/work/city.qgz")
    server.stop()


def test_a_failed_load_keeps_the_project_file_name(server, plugin_handlers, monkeypatch):
    server.iface = MagicMock()
    project = _project_at(plugin_handlers, monkeypatch, "/work/city.qgz")
    monkeypatch.setattr(server, "_read_project", lambda path: (False, []))

    with pytest.raises(plugin_handlers.project.CommandError):
        server.load_project("/typo/x.qgs")

    project.setFileName.assert_called_with("/work/city.qgz")


def test_a_checkpoint_copies_the_features_a_filter_hides(server, plugin_handlers, monkeypatch):
    layer = MagicMock()
    layer.type.return_value = plugin_handlers.session.LAYER_VECTOR
    layer.providerType.return_value = "memory"
    filters = ['"a" < 2']
    layer.subsetString.side_effect = lambda: filters[-1]
    layer.setSubsetString.side_effect = lambda subset: filters.append(subset) or True
    seen = []
    layer.materialize.side_effect = lambda request: seen.append(filters[-1])
    _project_at(plugin_handlers, monkeypatch, "", {"m": layer})

    server.create_checkpoint()

    assert seen == [""], "materialized with the filter cleared"
    assert filters[-1] == '"a" < 2', "and the filter put back"
    server.stop()


def test_a_restored_memory_layer_gets_its_filter_back(server, plugin_handlers, monkeypatch):
    # The project file keeps neither a memory layer's features nor its filter.
    server.iface = MagicMock()
    layer = MagicMock()
    layer.id.return_value = "m"
    layer.type.return_value = plugin_handlers.session.LAYER_VECTOR
    layer.providerType.return_value = "memory"
    layer.subsetString.return_value = '"a" < 2'
    project = _project_at(plugin_handlers, monkeypatch, "", {"m": layer})
    project.mapLayer.return_value = layer
    checkpoint = server.create_checkpoint()
    monkeypatch.setattr(server, "_read_project", lambda path: (True, []))
    layer.setSubsetString.reset_mock()

    server.restore_checkpoint(checkpoint["id"])

    layer.setSubsetString.assert_called_once_with('"a" < 2')
    server.stop()


def test_checkpoint_leaves_the_project_file_name_alone(server, plugin_handlers, monkeypatch):
    project = MagicMock()
    project.fileName.return_value = "/work/city.qgz"
    project.isDirty.return_value = False
    project.mapLayers.return_value = {}
    monkeypatch.setattr(plugin_handlers.session.QgsProject, "instance", lambda: project)

    server.create_checkpoint()

    written_to = project.write.call_args.args[0]
    assert written_to.endswith(".qgz") and written_to != "/work/city.qgz"
    project.setFileName.assert_called_with("/work/city.qgz")
    project.setDirty.assert_called_with(False)
    server.stop()


def test_a_checkpoint_id_is_not_reused_after_a_restart(server, plugin_handlers, monkeypatch):
    """The counter starts over with a new server; an id from before must stay unknown."""
    _project_at(plugin_handlers, monkeypatch, "", {})
    old_id = server.create_checkpoint()["id"]
    server.stop()
    restarted = type(server)()
    new_id = restarted.create_checkpoint()["id"]

    assert old_id.split("-")[0] == new_id.split("-")[0] == "cp1"
    assert old_id != new_id
    with pytest.raises(plugin_handlers.session.CommandError, match=f"Known checkpoints: {new_id}"):
        restarted.restore_checkpoint(old_id)
    restarted.stop()


def test_unknown_checkpoint_names_the_known_ones(server, plugin_handlers):
    with pytest.raises(plugin_handlers.session.CommandError, match="Known checkpoints: none"):
        server.restore_checkpoint("cp9")


# --- background jobs ---


class _Param:
    def __init__(self, name):
        self._name = name

    def name(self):
        return self._name

    def flags(self):
        return 0


@pytest.fixture
def algorithm(plugin_handlers, monkeypatch):
    processing = plugin_handlers.processing
    alg = MagicMock()
    alg.flags.return_value = 0

    class Output(_Param):
        pass

    output = Output("OUTPUT")
    alg.parameterDefinitions.return_value = [_Param("INPUT"), output]
    alg.destinationParameterDefinitions.return_value = [output]
    alg.checkParameterValues.return_value = (True, "")
    registry = processing.QgsApplication.processingRegistry.return_value
    monkeypatch.setattr(registry, "algorithmById", lambda alg_id: alg)
    monkeypatch.setattr(processing, "PROC_ALG_NO_THREADING", 4)
    monkeypatch.setattr(sys.modules["qgis.core"], "QgsProcessingDestinationParameter", Output)
    # OUTPUT is a feature sink: a temporary one is a memory layer the job would drop.
    monkeypatch.setattr(sys.modules["qgis.core"], "QgsProcessingParameterFeatureSink", Output)
    monkeypatch.setitem(sys.modules, "processing.tools", MagicMock())
    # The stub feedback base answers every call with None; QGIS's reports a float.
    monkeypatch.setattr(processing._CollectingFeedback, "progress", lambda self: 0.0, raising=False)
    return alg


def test_a_job_refuses_a_temporary_output_it_would_discard(server, algorithm, plugin_handlers):
    with pytest.raises(plugin_handlers.processing.CommandError, match="load_results=True"):
        server.start_processing_job("native:buffer", {"INPUT": "a", "OUTPUT": "TEMPORARY_OUTPUT"})
    assert server._jobs == {}


def test_a_main_thread_algorithm_is_refused(server, algorithm, plugin_handlers):
    algorithm.flags.return_value = 4
    with pytest.raises(plugin_handlers.processing.CommandError, match="execute_processing"):
        server.start_processing_job("qgis:something", {"OUTPUT": "/tmp/o.gpkg"})


def test_a_finished_job_reports_its_result_and_is_journaled_as_blocking(
    server, algorithm, monkeypatch
):
    monkeypatch.setattr(server, "_missing_outputs", lambda alg, params: [])
    job = server.start_processing_job("native:buffer", {"INPUT": "a", "OUTPUT": "/tmp/o.gpkg"})
    assert job["state"] == "running" and _commands(server) == []

    server._finish_job(server._jobs[job["id"]], True, {"OUTPUT": "/tmp/o.gpkg"})

    done = server.get_processing_job(job["id"])
    assert done["state"] == "succeeded" and done["result"] == {"OUTPUT": "/tmp/o.gpkg"}
    assert _commands(server) == ["execute_processing"]
    params = server._journal[0]["params"]
    assert params["parameters"] == {"INPUT": "a", "OUTPUT": "/tmp/o.gpkg"}
    assert params["timeout"] >= 55


def test_a_job_that_wrote_nothing_fails_and_is_not_journaled(server, algorithm, monkeypatch):
    monkeypatch.setattr(server, "_missing_outputs", lambda alg, params: ["/tmp/o.gpkg"])
    job = server.start_processing_job("native:buffer", {"OUTPUT": "/tmp/o.gpkg"})

    server._finish_job(server._jobs[job["id"]], True, {"OUTPUT": "/tmp/o.gpkg"})

    done = server.get_processing_job(job["id"])
    assert done["state"] == "failed" and "wrote no /tmp/o.gpkg" in done["error"]
    assert list(server._journal) == []


def test_a_cancelled_job_says_so(server, algorithm, monkeypatch):
    job_id = server.start_processing_job("native:buffer", {"OUTPUT": "/tmp/o.gpkg"})["id"]
    job = server._jobs[job_id]
    monkeypatch.setattr(job["feedback"], "isCanceled", lambda: True, raising=False)

    server.cancel_processing_job(job_id)
    server._finish_job(job, False, {})

    assert server.get_processing_job(job_id)["state"] == "cancelled"
    assert server.get_processing_job()["count"] == 1


def test_exported_script_keeps_code_that_ends_in_a_quote(server):
    code = "x = 1\nname = 'roads'"
    server._record("execute_code", {"code": code})
    script = server.export_session()["script"]

    tree = ast.parse(script)
    call = tree.body[-1].value
    assert ast.literal_eval(call.keywords[0].value) == code


def test_layers_a_job_journaled_mid_command_are_not_the_commands(server, monkeypatch):
    import qgis_mcp_plugin.server as mod

    layers = {}
    project = MagicMock()
    project.mapLayers.side_effect = lambda: dict(layers)
    monkeypatch.setattr(mod.QgsProject, "instance", lambda: project)

    def handler(key, value, **kwargs):
        # A background job finishes while this handler pumps the event loop.
        layers["job_layer"] = MagicMock(**{"name.return_value": "job"})
        server._record("execute_processing", {}, [("job_layer", "job")])
        layers["own_layer"] = MagicMock(**{"name.return_value": "own"})
        return {}

    monkeypatch.setattr(server, "set_project_variable", handler)
    response = server._dispatch(
        {"type": "set_project_variable", "params": {"key": "k", "value": "v"}}
    )

    assert response["status"] == "success", response
    assert server._journal[-1]["creates"] == [("own_layer", "own")]


def test_only_the_unavailable_layers_dialog_is_dismissed(plugin_handlers, monkeypatch):
    base = plugin_handlers.base
    dialogs = []

    def modal(class_name):
        dialog = MagicMock()
        dialog.metaObject.return_value.className.return_value = class_name
        dialogs.append(dialog)
        return dialog

    for name in ("QgsHandleBadLayers", "QMessageBox"):
        monkeypatch.setattr(base.QApplication, "activeModalWidget", lambda n=name: modal(n))
        base.HandlerBase._dismiss_unavailable_layers_dialog()

    assert dialogs[0].reject.called and not dialogs[1].reject.called


def test_restore_reports_layers_whose_source_went_missing(server, plugin_handlers, monkeypatch):
    server.iface = MagicMock()
    checkpoint = server.create_checkpoint()
    monkeypatch.setattr(server, "_read_project", lambda path: (True, ["roads"]))

    response = server.restore_checkpoint(checkpoint["id"])

    assert response["unavailable_layers"] == ["roads"]
    server.stop()


def test_a_checkpoint_refuses_a_filter_qgis_will_not_lift(server, plugin_handlers, monkeypatch):
    """Under an edit session setSubsetString returns False: copying only what the
    filter shows would lose every hidden feature on restore (truncate, refill)."""
    layer = MagicMock()
    layer.type.return_value = plugin_handlers.session.LAYER_VECTOR
    layer.providerType.return_value = "memory"
    layer.name.return_value = "pts"
    layer.subsetString.return_value = '"a" < 2'
    layer.setSubsetString.return_value = False
    project = _project_at(plugin_handlers, monkeypatch, "", {"m": layer})

    with pytest.raises(plugin_handlers.session.CommandError, match=r"'pts'.*being edited"):
        server.create_checkpoint()

    layer.materialize.assert_not_called()
    project.write.assert_not_called()
    assert server.list_checkpoints()["count"] == 0
    server.stop()


def _record_credentials(plugin_handlers):
    """A callable that notes which QgsCredentials instance was current when called."""
    base = plugin_handlers.base
    seen = []

    def call(*_args, **_kwargs):
        seen.append(base.QgsCredentials.instance())
        return True

    return base, seen, call


def test_project_reads_never_open_the_credentials_dialog(plugin_handlers, monkeypatch):
    """#37 via load_project / restore_checkpoint: a PG layer with a stale password."""
    base, seen, read = _record_credentials(plugin_handlers)
    project = MagicMock()
    project.read.side_effect = read
    project.mapLayers.return_value = {}
    monkeypatch.setattr(base.QgsProject, "instance", lambda: project)

    assert base.HandlerBase._read_project("/p.qgz") == (True, [])
    assert len(seen) == 1 and isinstance(seen[0], base._QuietCredentials)
    assert base.QgsCredentials.instance() == "gui-dialog", "the GUI handler is put back"


def test_layer_loads_never_open_the_credentials_dialog(server, plugin_handlers, monkeypatch):
    """#37 via add_vector_layer(provider="postgres"): the prompt opens in the constructor."""
    base, seen, construct = _record_credentials(plugin_handlers)
    layer = MagicMock()
    layer_class = MagicMock(side_effect=lambda *a: construct() and layer)
    monkeypatch.setattr(plugin_handlers.layers.QgsProject, "instance", MagicMock())

    assert server._add_layer("dbname='x' table=t", "t", "postgres", layer_class, "Vector") is layer
    assert len(seen) == 1 and isinstance(seen[0], base._QuietCredentials)
    assert base.QgsCredentials.instance() == "gui-dialog"


def _running_job(server, algorithm, monkeypatch, params):
    monkeypatch.setattr(server, "_missing_outputs", lambda alg, p: [])
    return server.start_processing_job("native:buffer", params)


@pytest.mark.parametrize(
    "replace",
    [
        lambda s: s.load_project("/p.qgz"),
        lambda s: s.restore_checkpoint("cp1"),
        lambda s: s.create_new_project("/n.qgz"),
    ],
)
def test_the_project_is_not_replaced_under_a_running_job(
    server, algorithm, plugin_handlers, monkeypatch, replace
):
    """The worker thread could be reading layers the main thread deletes."""
    server.iface = MagicMock()
    job = _running_job(server, algorithm, monkeypatch, {"INPUT": "a", "OUTPUT": "/tmp/o.gpkg"})
    read = MagicMock()
    monkeypatch.setattr(server, "_read_project", read)
    server._checkpoints["cp1"] = {"path": "/cp1.qgz"}

    with pytest.raises(
        plugin_handlers.base.CommandError, match=f"{job['id']}.*cancel_processing_job"
    ):
        replace(server)
    read.assert_not_called()
    server.iface.newProject.assert_not_called()

    # Finished, it no longer blocks anything.
    server._finish_job(server._jobs[job["id"]], True, {"OUTPUT": "/tmp/o.gpkg"})
    _project_at(plugin_handlers, monkeypatch, "")
    read.return_value = (True, [])
    server.load_project("/p.qgz")
    server.stop()


def test_only_a_layer_a_running_job_uses_is_kept_from_removal(
    server, algorithm, plugin_handlers, monkeypatch
):
    _running_job(server, algorithm, monkeypatch, {"INPUT": ["roads_1"], "OUTPUT": "/tmp/o.gpkg"})
    project = MagicMock()
    monkeypatch.setattr(plugin_handlers.layers.QgsProject, "instance", lambda: project)

    def layer(lid, name):
        lyr = MagicMock()
        lyr.id.return_value, lyr.name.return_value, lyr.source.return_value = lid, name, f"/{name}"
        return lyr

    monkeypatch.setattr(
        server, "_layer", lambda lid: layer(lid, {"roads_1": "roads"}.get(lid, "x"))
    )
    with pytest.raises(plugin_handlers.base.CommandError, match="use it"):
        server.remove_layer("roads_1")
    project.removeMapLayer.assert_not_called()

    assert server.remove_layer("rivers_2") == {"ok": True}
    project.removeMapLayer.assert_called_once_with("rivers_2")
    server.stop()


@pytest.mark.parametrize(
    "code", ["a = 1\nb = '\x00'\n", "a = 1\r\nb = 2\n", "a = 1\nb = '\ud800'\n"]
)
def test_exported_script_survives_text_a_raw_block_cannot_hold(server, tmp_path, code):
    """A NUL made the replay script fail to compile; a lone surrogate made the write raise."""
    server._record("execute_code", {"code": code}, [])
    path = tmp_path / "replay.py"
    server.export_session(path=str(path))
    source = path.read_text(encoding="utf-8")
    tree = ast.parse(source)
    literals = [n.value for n in ast.walk(tree) if isinstance(n, ast.Constant)]
    assert code in literals, "the value replays exactly"
