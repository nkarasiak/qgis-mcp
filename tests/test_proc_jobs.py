"""start_processing_job when QGIS cancels the task in its constructor (prepare failed).

QgsProcessingAlgRunnerTask runs the algorithm's prepare() in its constructor and calls
cancel() when it fails. A task cancelled before addTask never runs and never emits
`executed`, so the job used to stay "running" forever with its output files backdated.
checkParameterValues does not catch every such case: native:zonalstatisticsfb with
RASTER_BAND=99 passes it and fails in prepare().
"""

import os
import sys
from unittest.mock import MagicMock

import pytest


class _Param:
    def __init__(self, name):
        self._name = name

    def name(self):
        return self._name

    def flags(self):
        return 0


@pytest.fixture
def server(plugin_handlers, monkeypatch):
    processing = plugin_handlers.processing
    alg = MagicMock()
    alg.flags.return_value = 0
    alg.parameterDefinitions.return_value = [_Param("RASTER_BAND"), _Param("OUTPUT")]
    alg.destinationParameterDefinitions.return_value = [_Param("OUTPUT")]
    alg.checkParameterValues.return_value = (True, "")
    registry = processing.QgsApplication.processingRegistry.return_value
    monkeypatch.setattr(registry, "algorithmById", lambda alg_id: alg)
    monkeypatch.setattr(processing, "PROC_ALG_NO_THREADING", 4)
    monkeypatch.setattr(sys.modules["qgis.core"], "QgsProcessingParameterFeatureSink", _Param)
    monkeypatch.setitem(sys.modules, "processing.tools", MagicMock())

    class _FailedPrepareTask:
        def __init__(self, alg, parameters, context, feedback):
            # What QgsProcessingAlgRunnerTask's constructor does when prepare() throws.
            feedback.errors.append("Invalid band number for BAND (99)")
            feedback.isCanceled = lambda: True

    monkeypatch.setattr(sys.modules["qgis.core"], "QgsProcessingAlgRunnerTask", _FailedPrepareTask)

    class Server(processing.ProcessingHandlers):
        LOG_TAG = "test"

    srv = Server()
    srv._jobs = {}
    srv._job_ids = iter(range(1, 100))
    return srv


@pytest.fixture
def buffer_task(plugin_handlers, monkeypatch, server):
    processing = plugin_handlers.processing
    alg = processing.QgsApplication.processingRegistry().algorithmById("native:buffer")
    alg.parameterDefinitions.return_value = [_Param("DISTANCE"), _Param("OUTPUT")]
    task = MagicMock()
    monkeypatch.setattr(sys.modules["qgis.core"], "QgsProcessingAlgRunnerTask", task)
    feedback = MagicMock(isCanceled=lambda: False, progress=lambda: 0)
    monkeypatch.setattr(processing, "_CollectingFeedback", lambda: feedback)
    monkeypatch.setattr(server, "_output_paths", lambda algorithm, parameters: [])
    return task


def test_job_refuses_unknown_parameter_before_preparing_task(server, plugin_handlers, buffer_task):
    processing = plugin_handlers.processing
    with pytest.raises(processing.CommandError, match=r"distance.*native:buffer.*DISTANCE.*OUTPUT"):
        server.start_processing_job("native:buffer", {"distance": 3}, load_results=True)

    buffer_task.assert_not_called()
    assert server._jobs == {}


def test_job_passes_exact_parameter_name_to_task(server, buffer_task):
    job = server.start_processing_job("native:buffer", {"DISTANCE": 3}, load_results=True)
    assert job["state"] == "running"
    assert buffer_task.call_args.args[1]["DISTANCE"] == 3


def test_a_task_qgis_cancelled_before_it_started_is_refused(server, plugin_handlers, tmp_path):
    out = tmp_path / "zonal.gpkg"
    out.write_bytes(b"from an earlier run")
    stamp = os.stat(out).st_mtime_ns

    with pytest.raises(plugin_handlers.processing.CommandError, match="Invalid band number"):
        server.start_processing_job(
            "native:zonalstatisticsfb", {"RASTER_BAND": 99, "OUTPUT": str(out)}
        )

    assert server._jobs == {}, "a job that never runs must not be listed as running"
    assert os.stat(out).st_mtime_ns == stamp, "nothing is left backdated"
