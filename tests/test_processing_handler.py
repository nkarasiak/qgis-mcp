"""execute_processing's load_results path against a stubbed qgis (#46).

`processing.runAndLoadResults` rewrites the destination entries of the parameters dict in
place (into `QgsProcessingOutputLayerDefinition`), so the output verification added for
issue #40 has to run against a snapshot taken before the run or it silently stops checking
anything.
"""

import os
import re
import sys
from dataclasses import dataclass

import pytest


class _OutputLayerDefinition:
    """Stand-in for what runAndLoadResults writes back into the parameters dict."""

    def __init__(self, sink):
        self.sink = sink


@pytest.fixture
def processing(plugin_handlers, monkeypatch):
    class Server(plugin_handlers.processing.ProcessingHandlers):
        LOG_TAG = "test"

    server = Server()
    server._jobs = {}  # QgisMCPServer.__init__ sets it
    calls = {"runner": None, "checked": None, "context": None}
    registry = plugin_handlers.processing.QgsApplication.processingRegistry.return_value
    alg = registry.algorithmById.return_value
    names = ["INPUT", "INPUT_LAYER", "DISTANCE", "OUTPUT"]
    monkeypatch.setattr(alg, "parameterDefinitions", lambda: [_Param(name) for name in names])
    monkeypatch.setattr(server, "_output_paths", lambda alg, params: [])

    def run(algorithm, parameters, feedback=None, context=None):
        calls["runner"] = "run"
        calls["context"] = context
        return {"OUTPUT": parameters["OUTPUT"]}

    def run_and_load_results(algorithm, parameters, feedback=None, context=None):
        calls["runner"] = "runAndLoadResults"
        parameters["OUTPUT"] = _OutputLayerDefinition(parameters["OUTPUT"])
        return {"OUTPUT": "output layer"}

    monkeypatch.setattr(sys.modules["processing"], "run", run)
    monkeypatch.setattr(sys.modules["processing"], "runAndLoadResults", run_and_load_results)

    def missing_outputs(algorithm, parameters):
        calls["checked"] = dict(parameters)
        return []

    monkeypatch.setattr(server, "_missing_outputs", missing_outputs)
    return server, calls


def _project(plugin_handlers, monkeypatch, *snapshots):
    """Make QgsProject.instance().mapLayers() return each snapshot in turn."""
    project = plugin_handlers.processing.QgsProject.instance.return_value
    monkeypatch.setattr(project.mapLayers, "side_effect", list(snapshots))
    return project


class _Layer:
    def __init__(self, name):
        self._name = name

    def name(self):
        return self._name


def test_load_results_runs_the_loading_variant_and_reports_the_new_layers(
    processing, plugin_handlers, monkeypatch
):
    server, calls = processing
    _project(
        plugin_handlers,
        monkeypatch,
        {"old_1": _Layer("cities")},
        {"old_1": _Layer("cities"), "new_1": _Layer("Buffered")},
    )

    response = server.execute_processing(
        "native:buffer", {"INPUT": "cities", "OUTPUT": "TEMPORARY_OUTPUT"}, load_results=True
    )

    assert calls["runner"] == "runAndLoadResults"
    assert response["loaded_layers"] == [{"id": "new_1", "name": "Buffered"}]


def test_default_stays_on_processing_run_and_loads_nothing(processing):
    server, calls = processing

    response = server.execute_processing("native:buffer", {"INPUT": "c", "OUTPUT": "/tmp/o.gpkg"})

    assert calls["runner"] == "run"
    assert "loaded_layers" not in response


def test_output_verification_survives_the_parameter_rewrite(
    processing, plugin_handlers, monkeypatch
):
    """#40's check must see the path the caller asked for, not the rewritten value."""
    server, calls = processing
    _project(plugin_handlers, monkeypatch, {}, {})

    server.execute_processing(
        "native:buffer", {"INPUT": "c", "OUTPUT": "/tmp/out.gpkg"}, load_results=True
    )

    assert calls["checked"]["OUTPUT"] == "/tmp/out.gpkg"


def test_failed_run_reports_the_engine_reason_not_just_the_generic_message(
    processing, plugin_handlers, monkeypatch
):
    """processing.run raises a generic exception; the real reason went to the feedback."""
    server, _ = processing

    def run(algorithm, parameters, feedback=None, context=None):
        # What _ResponsiveFeedback.reportError collects (the stub base has no reportError).
        feedback.errors.append("Input layer has fewer than 3 points")
        raise Exception("There were errors executing the algorithm.")

    monkeypatch.setattr(sys.modules["processing"], "run", run)
    CommandError = plugin_handlers.processing.CommandError

    with pytest.raises(CommandError) as excinfo:
        server.execute_processing("native:voronoipolygons", {"INPUT": "c"})

    message = str(excinfo.value)
    assert "There were errors executing the algorithm." in message
    assert "Input layer has fewer than 3 points" in message


@pytest.fixture
def dataobjects(monkeypatch):
    """Stub processing.tools.dataobjects; createContext returns one recording context."""
    from unittest.mock import MagicMock

    module = MagicMock()
    monkeypatch.setitem(sys.modules, "processing.tools", MagicMock(dataobjects=module))
    monkeypatch.setitem(sys.modules, "processing.tools.dataobjects", module)
    return module


def test_default_run_leaves_the_context_to_processing(processing):
    server, calls = processing

    server.execute_processing("native:buffer", {"INPUT": "c", "OUTPUT": "/tmp/o.gpkg"})

    assert calls["context"] is None


def test_ellipsoid_is_set_on_the_processing_context(processing, dataobjects):
    """Argleton c008/c023: WGS84 areas were measured on the project's ellipsoid."""
    server, calls = processing

    server.execute_processing(
        "native:exportaddgeometrycolumns",
        {"INPUT": "c", "OUTPUT": "TEMPORARY_OUTPUT"},
        ellipsoid="EPSG:7030",
    )

    context = dataobjects.createContext.return_value
    assert calls["context"] is context
    context.setEllipsoid.assert_called_once_with("EPSG:7030")


def test_unknown_ellipsoid_is_refused_before_running(
    processing, plugin_handlers, dataobjects, monkeypatch
):
    server, calls = processing
    params = plugin_handlers.processing.QgsEllipsoidUtils.ellipsoidParameters.return_value
    monkeypatch.setattr(params, "valid", False)

    with pytest.raises(plugin_handlers.processing.CommandError, match="Unknown ellipsoid"):
        server.execute_processing("native:buffer", {"INPUT": "c"}, ellipsoid="bogus")

    assert calls["runner"] is None


# --- every _run_alg caller surfaces the algorithm's reason -------------------


def _failing_run(*reasons):
    def run(algorithm, parameters, feedback=None, context=None):
        feedback.errors.extend(reasons)
        raise Exception("There were errors executing the algorithm.")

    return run


def test_run_alg_callers_get_the_reason_as_a_command_error(
    processing, plugin_handlers, monkeypatch
):
    """zonal_statistics & co. used to surface the generic text as an internal error."""
    server, _ = processing
    monkeypatch.setattr(
        sys.modules["processing"], "run", _failing_run("Invalid band number for BAND (5)")
    )

    with pytest.raises(plugin_handlers.processing.CommandError) as excinfo:
        server._run_alg("native:zonalstatisticsfb", {"INPUT": "c"})

    assert "Invalid band number for BAND (5)" in str(excinfo.value)


def test_unknown_algorithm_is_named_before_runAndLoadResults_trips_on_it(
    processing, plugin_handlers, monkeypatch
):
    server, calls = processing
    registry = plugin_handlers.processing.QgsApplication.processingRegistry.return_value
    monkeypatch.setattr(registry.algorithmById, "return_value", None)

    with pytest.raises(plugin_handlers.processing.CommandError, match="not found: gdal:translate"):
        server.execute_processing("gdal:translate", {"OUTPUT": "/tmp/o.tif"}, load_results=True)
    assert calls["runner"] is None


def test_unknown_parameter_is_refused_before_processing(processing, plugin_handlers):
    server, calls = processing
    params = {"INPUT": "cities", "distance": 3, "OUTPUT": "memory:"}

    with pytest.raises(plugin_handlers.processing.CommandError, match=r"distance.*DISTANCE"):
        server.execute_processing("native:buffer", params)
    assert calls["runner"] is None


def test_batch_refuses_only_the_run_with_an_unknown_parameter(processing):
    server, _ = processing
    params = {"INPUT": "cities", "OUTPUT": "memory:"}
    response = server.execute_processing_batch(
        "native:buffer", [dict(params, distance=3), dict(params, DISTANCE=3)]
    )

    bad, good = response["results"]
    assert bad["status"] == "error"
    assert "distance" in bad["message"] and "DISTANCE" in bad["message"]
    assert good["status"] == "success"


def test_batch_run_error_carries_the_reason(processing, monkeypatch):
    server, _ = processing
    monkeypatch.setattr(sys.modules["processing"], "run", _failing_run("bad input"))

    response = server.execute_processing_batch("native:buffer", [{"INPUT": "c"}])

    assert response["results"][0]["status"] == "error"
    assert "bad input" in response["results"][0]["message"]


def test_missing_output_message_keeps_every_reported_error(processing, monkeypatch):
    """GDAL's first stderr line is often a warning; the exit code comes last."""
    server, _ = processing
    monkeypatch.setattr(server, "_missing_outputs", lambda alg, params: ["/tmp/o.tif"])

    def run(algorithm, parameters, feedback=None, context=None):
        feedback.errors.extend(["Warning 1: harmless", "Process returned error code 1"])
        return {"OUTPUT": parameters["OUTPUT"]}

    monkeypatch.setattr(sys.modules["processing"], "run", run)

    with pytest.raises(Exception, match="Process returned error code 1"):
        server._run_alg("gdal:translate", {"OUTPUT": "/tmp/o.tif"})


def test_cancelled_run_that_raises_reports_the_timeout(processing, plugin_handlers, monkeypatch):
    server, _ = processing

    def run(algorithm, parameters, feedback=None, context=None):
        feedback.timed_out = True
        raise Exception("Processing cancelled")

    monkeypatch.setattr(sys.modules["processing"], "run", run)

    with pytest.raises(plugin_handlers.processing.CommandError, match="cancelled after"):
        server._run_alg("native:buffer", {"INPUT": "c"})


# --- raster_calculator -------------------------------------------------------


@dataclass(frozen=True)
class _Crs:
    code: str

    def authid(self):
        return self.code


class _CalcNode:
    """QgsRasterCalcNode as measured on 3.34 and 4.4: None for a syntax error, else the
    refs the expression names, in its order. toString() quotes them and keeps
    backslashes; cleanRasterReferences() drops both."""

    tRasterRef = 3

    def __init__(self, expression):
        self._expression = expression

    def toString(self):
        return self._expression

    @staticmethod
    def parseRasterCalcString(expression, _error):
        return None if expression.rstrip().endswith("+") else _CalcNode(expression)

    def findNodes(self, _type):
        return [_CalcNode(ref) for ref in re.findall(r'"[^"]+@\d+"', self._expression)]

    def cleanRasterReferences(self):
        return [n.toString()[1:-1].replace("\\", "") for n in self.findNodes(self.tRasterRef)]


class _Raster:
    def __init__(self, handlers, lid, name, provider="gdal", crs="EPSG:32631", grid=None):
        self._type = handlers.processing.LAYER_RASTER
        self._grid = grid or lid
        self._id, self._name, self._provider, self._crs = lid, name, provider, crs

    def type(self):
        return self._type

    def id(self):
        return self._id

    def name(self):
        return self._name

    def providerType(self):
        return self._provider

    def bandCount(self):
        return 1

    def crs(self):
        return _Crs(self._crs)

    def extent(self):
        return f"extent-of-{self._grid}"

    def width(self):
        return 4

    def height(self):
        return 4


@pytest.fixture
def calculator(plugin_handlers, monkeypatch):
    """Record the QgsRasterCalculator constructor arguments; succeed by default."""
    calls = {}

    class Calc:
        def __init__(self, *args):
            calls["args"] = args

        def processCalculation(self):
            return 0

        def lastError(self):
            return ""

    monkeypatch.setattr(sys.modules["qgis.analysis"], "QgsRasterCalculator", Calc)
    monkeypatch.setattr(sys.modules["qgis.analysis"], "QgsRasterCalcNode", _CalcNode)

    class Server(plugin_handlers.processing.ProcessingHandlers):
        LOG_TAG = "test"

    def load(*layers):
        project = plugin_handlers.processing.QgsProject.instance.return_value
        monkeypatch.setattr(
            project.mapLayers, "return_value", {layer.id(): layer for layer in layers}
        )

    return Server(), calls, load


def test_raster_calculator_writes_the_reference_crs_not_the_first_entrys(
    calculator, plugin_handlers
):
    """Argleton-class silent error: z32 loaded first used to label z31's grid EPSG:32632."""
    server, calls, load = calculator
    load(
        _Raster(plugin_handlers, "z32_id", "z32", crs="EPSG:32632"),
        _Raster(plugin_handlers, "z31_id", "z31", crs="EPSG:32631"),
    )

    response = server.raster_calculator('"z31@1"', "/tmp/o.tif", reference_layer="z31_id")

    args = calls["args"]
    assert args[3] == "extent-of-z31_id"
    assert args[4].authid() == "EPSG:32631", "output CRS must be the reference layer's"
    assert response["crs"] == "EPSG:32631"


def test_raster_calculator_refuses_an_unknown_reference_layer(calculator, plugin_handlers):
    server, _, load = calculator
    load(_Raster(plugin_handlers, "a_id", "a"))

    with pytest.raises(plugin_handlers.processing.CommandError, match="not found"):
        server.raster_calculator('"a@1"', "/tmp/o.tif", reference_layer="typo")


def test_raster_calculator_refuses_an_ambiguous_layer_name(calculator, plugin_handlers):
    server, _, load = calculator
    load(_Raster(plugin_handlers, "d1", "dem"), _Raster(plugin_handlers, "d2", "dem"))

    with pytest.raises(plugin_handlers.processing.CommandError, match="Ambiguous raster name"):
        server.raster_calculator('"dem@1" * 2', "/tmp/o.tif", reference_layer="d1")


def test_raster_calculator_ignores_duplicates_the_expression_does_not_use(
    calculator, plugin_handlers
):
    server, _, load = calculator
    load(
        _Raster(plugin_handlers, "d1", "dem"),
        _Raster(plugin_handlers, "d2", "dem"),
        _Raster(plugin_handlers, "s", "slope"),
    )

    response = server.raster_calculator('"slope@1" > 30', "/tmp/o.tif", reference_layer="s")

    assert response["ok"]


def test_raster_calculator_default_reference_skips_web_rasters(calculator, plugin_handlers):
    server, calls, load = calculator
    load(
        _Raster(plugin_handlers, "osm", "OSM", provider="wms"),
        _Raster(plugin_handlers, "dem_id", "dem"),
    )

    response = server.raster_calculator('"dem@1"', "/tmp/o.tif")

    assert calls["args"][3] == "extent-of-dem_id"
    assert response["reference_layer_id"] == "dem_id"


def test_raster_calculator_default_reference_is_a_raster_the_expression_names(
    calculator, plugin_handlers
):
    """#86: the project's first raster lent its grid to an expression not using it."""
    server, calls, load = calculator
    load(_Raster(plugin_handlers, "a_id", "a-dem"), _Raster(plugin_handlers, "s_id", "s2"))

    response = server.raster_calculator('"s2@1" * 2', "/tmp/o.tif")

    assert calls["args"][3] == "extent-of-s_id"
    assert response["reference_layer_id"] == "s_id"
    assert "warnings" not in response


def test_raster_calculator_warns_when_the_rasters_it_names_differ_in_grid(
    calculator, plugin_handlers
):
    server, _, load = calculator
    load(
        _Raster(plugin_handlers, "a_id", "a"),
        _Raster(plugin_handlers, "b_id", "b"),
        _Raster(plugin_handlers, "c_id", "c", grid="b_id"),
    )

    mixed = server.raster_calculator('"b@1" + "a@1"', "/tmp/o.tif")
    same = server.raster_calculator('"b@1" + "c@1"', "/tmp/o.tif")
    chosen = server.raster_calculator('"b@1" + "a@1"', "/tmp/o.tif", reference_layer="a")

    assert mixed["reference_layer_id"] == "b_id", "the first one the expression names"
    assert "a had another grid" in mixed["warnings"][0]
    assert mixed["warning_count"] == 1
    assert "warnings" not in same
    assert "warnings" not in chosen, "the caller picked the grid"


def test_raster_calculator_does_not_mistake_a_name_for_part_of_another(calculator, plugin_handlers):
    """'dem' used to be found inside '"a-dem@1"', refusing it over two unrelated layers."""
    server, _, load = calculator
    load(
        _Raster(plugin_handlers, "d1", "dem"),
        _Raster(plugin_handlers, "d2", "dem"),
        _Raster(plugin_handlers, "a_id", "a-dem"),
    )

    assert server.raster_calculator('"a-dem@1"', "/tmp/o.tif")["reference_layer_id"] == "a_id"


def test_raster_calculator_warns_about_a_raster_that_is_not_a_file_too(calculator, plugin_handlers):
    """It cannot lend its grid, but it is resampled to the output's like any other."""
    server, _, load = calculator
    load(
        _Raster(plugin_handlers, "w_id", "coverage", provider="wcs"),
        _Raster(plugin_handlers, "d_id", "dem"),
    )

    response = server.raster_calculator('"coverage@1" * "dem@1"', "/tmp/o.tif")

    assert response["reference_layer_id"] == "d_id"
    assert "coverage had another grid" in response["warnings"][0]


@pytest.mark.parametrize("others", [[], ["ab"]])
def test_raster_calculator_keeps_a_backslash_in_a_layer_name(calculator, plugin_handlers, others):
    """The calculator does, so dropping it refused the layer or took the grid of "ab"."""
    server, _, load = calculator
    load(
        *(_Raster(plugin_handlers, name, name) for name in others),
        _Raster(plugin_handlers, "slash_id", "a\\b"),
    )

    response = server.raster_calculator('"a\\b@1"', "/tmp/o.tif")

    assert response["reference_layer_id"] == "slash_id"


@pytest.mark.parametrize(
    ("expression", "message"),
    [
        ("1 + 1", "pass reference_layer"),
        ('"osm@1"', "pass reference_layer"),
        ('"typo@1" * 2', "No loaded raster band matches typo@1"),
        ('"a@1" +', "Invalid raster calculator expression"),
    ],
)
def test_raster_calculator_refuses_what_gives_no_grid(
    calculator, plugin_handlers, expression, message
):
    server, calls, load = calculator
    load(
        _Raster(plugin_handlers, "a_id", "a"),
        _Raster(plugin_handlers, "osm_id", "osm", provider="wms"),
    )

    with pytest.raises(plugin_handlers.processing.CommandError, match=message):
        server.raster_calculator(expression, "/tmp/o.tif")
    assert "args" not in calls


def test_raster_calculator_failure_carries_last_error(calculator, plugin_handlers, monkeypatch):
    server, _, load = calculator
    load(_Raster(plugin_handlers, "a_id", "a"))
    calc = sys.modules["qgis.analysis"].QgsRasterCalculator
    monkeypatch.setattr(calc, "processCalculation", lambda self: 2)
    monkeypatch.setattr(calc, "lastError", lambda self: "Could not open input a@1")

    with pytest.raises(plugin_handlers.processing.CommandError, match="Could not open input"):
        server.raster_calculator('"a@1"', "/tmp/o.tif")


# --- ellipsoid on batch and model runs ----------------------------------------


def test_batch_runs_measure_on_the_requested_ellipsoid(processing, dataobjects):
    server, calls = processing

    response = server.execute_processing_batch(
        "native:exportaddgeometrycolumns",
        [{"INPUT": "c", "OUTPUT": "TEMPORARY_OUTPUT"}],
        ellipsoid="EPSG:7030",
    )

    assert response["results"][0]["status"] == "success"
    assert calls["context"] is dataobjects.createContext.return_value
    dataobjects.createContext.return_value.setEllipsoid.assert_called_with("EPSG:7030")


def test_batch_refuses_an_unknown_ellipsoid_before_any_run(
    processing, plugin_handlers, dataobjects, monkeypatch
):
    server, calls = processing
    params = plugin_handlers.processing.QgsEllipsoidUtils.ellipsoidParameters.return_value
    monkeypatch.setattr(params, "valid", False)

    with pytest.raises(plugin_handlers.processing.CommandError, match="Unknown ellipsoid"):
        server.execute_processing_batch("native:buffer", [{"INPUT": "c"}], ellipsoid="bogus")

    assert calls["runner"] is None


class _Param:
    def __init__(self, name, destination=False):
        self._name, self._destination = name, destination

    def name(self):
        return self._name

    def isDestination(self):
        return self._destination


@pytest.fixture
def model(processing, plugin_handlers, monkeypatch):
    """A registered model with an INPUT and the given sink names."""
    registry = plugin_handlers.processing.QgsApplication.processingRegistry.return_value
    alg = registry.algorithmById.return_value

    def define(*sinks):
        params = [_Param("INPUT")] + [_Param(s, destination=True) for s in sinks]
        monkeypatch.setattr(alg, "parameterDefinitions", lambda: params)

    define("OUTPUT")
    return processing, define


def _run_model_parameters(server, monkeypatch, parameters):
    seen = {}

    def run_alg(target, params, feedback, context=None):
        seen.update(params)
        return {}

    monkeypatch.setattr(server, "_run_alg", run_alg)
    server.run_model("model:m", parameters)
    return seen


@pytest.mark.parametrize("sink", ["fancyout", "s1:FancyOut"])
def test_run_model_routes_a_declared_output_name_to_the_renamed_sink(model, monkeypatch, sink):
    (server, _), define = model
    define(sink)

    seen = _run_model_parameters(server, monkeypatch, {"INPUT": "l", "FancyOut": "/o.gpkg"})

    assert seen == {"INPUT": "l", sink: "/o.gpkg"}


def test_run_model_refuses_a_key_the_model_does_not_have(model, plugin_handlers, monkeypatch):
    (server, _), _ = model

    with pytest.raises(plugin_handlers.processing.CommandError, match="'INPT' is not a param"):
        _run_model_parameters(server, monkeypatch, {"INPT": "l"})


def test_run_model_refuses_a_name_two_sinks_share(model, plugin_handlers, monkeypatch):
    (server, _), define = model
    define("s1:out", "s2:out")

    with pytest.raises(plugin_handlers.processing.CommandError, match="ambiguous"):
        _run_model_parameters(server, monkeypatch, {"out": "/o.gpkg"})


def test_expression_parameters_pass_the_formula_through(plugin_handlers):
    """'=$area' on FORMULA must reach the algorithm as text, not be evaluated
    once at model level with no feature (#56)."""
    server = plugin_handlers.processing.ProcessingHandlers()
    src = plugin_handlers.processing.QgsProcessingModelChildParameterSource
    src.reset_mock()

    server._build_param_source("=$area", set(), set(), per_feature=True)
    src.fromStaticValue.assert_called_once_with("$area")
    src.fromExpression.assert_not_called()

    server._build_param_source("=@dist * 2", set(), set())
    src.fromExpression.assert_called_once_with("@dist * 2")


def test_run_model_measures_on_the_requested_ellipsoid(model, dataobjects):
    (server, calls), _ = model

    server.run_model("model:areas", {"OUTPUT": "TEMPORARY_OUTPUT"}, ellipsoid="EPSG:7030")

    assert calls["context"] is dataobjects.createContext.return_value
    dataobjects.createContext.return_value.setEllipsoid.assert_called_with("EPSG:7030")


def test_run_model_default_leaves_the_context_to_processing(model):
    (server, calls), _ = model

    server.run_model("model:areas", {"OUTPUT": "TEMPORARY_OUTPUT"})

    assert calls["context"] is None


# --- outputs come back as JSON values -----------------------------------------


class _MapLayer:
    def __init__(self, lid):
        self._id = lid

    def id(self):
        return self._id

    def name(self):
        return "Buffered"


@pytest.fixture
def outputs(processing, plugin_handlers, monkeypatch):
    server, _ = processing
    monkeypatch.setattr(plugin_handlers.processing, "QgsMapLayer", _MapLayer)
    project = plugin_handlers.processing.QgsProject.instance.return_value

    def run_returning(result, in_project=()):
        monkeypatch.setattr(sys.modules["processing"], "run", lambda *a, **k: result)
        monkeypatch.setattr(
            project, "mapLayer", lambda lid: object() if lid in in_project else None
        )
        return server

    return run_returning


def test_numeric_outputs_stay_numbers(outputs):
    server = outputs({"MEAN": 1.5, "COUNT": 3, "NULL_VALUES": None, "OUTPUT_HTML_FILE": "/t.html"})

    result = server.execute_processing("qgis:basicstatisticsforfields", {"INPUT_LAYER": "c"})

    assert result["result"] == {
        "MEAN": 1.5,
        "COUNT": 3,
        "NULL_VALUES": None,
        "OUTPUT_HTML_FILE": "/t.html",
    }


def test_a_temporary_layer_output_says_it_is_discarded(outputs):
    """It used to come back as its repr, for a layer gone once the call returned."""
    server = outputs({"OUTPUT": _MapLayer("buf_1")})

    out = server.execute_processing("native:buffer", {"INPUT": "c", "OUTPUT": "TEMPORARY_OUTPUT"})

    assert out["result"]["OUTPUT"]["id"] == "buf_1"
    assert out["result"]["OUTPUT"]["discarded"] is True


def test_a_layer_output_in_the_project_is_just_its_id(outputs):
    server = outputs({"OUTPUT": _MapLayer("buf_1")}, in_project=("buf_1",))

    out = server.execute_processing("native:buffer", {"INPUT": "c", "OUTPUT": "TEMPORARY_OUTPUT"})

    assert out["result"]["OUTPUT"] == {"id": "buf_1", "name": "Buffered"}


def test_spatial_join_reports_method_and_how_much_joined(plugin_handlers, monkeypatch):
    """First match drops extra matches; the count and method make that visible."""
    from unittest.mock import MagicMock

    layer = MagicMock()
    layer.type.return_value = plugin_handlers.base.LAYER_VECTOR
    layer.featureCount.return_value = 3
    qgs_project = MagicMock()
    qgs_project.instance.return_value.mapLayer.return_value = layer
    monkeypatch.setattr(plugin_handlers.base, "QgsProject", qgs_project)

    class Server(plugin_handlers.processing.ProcessingHandlers, plugin_handlers.base.HandlerBase):
        LOG_TAG = "test"

        def _run_alg(self, algorithm, parameters, *args, **kwargs):
            return {"OUTPUT": "/tmp/joined.gpkg", "JOINED_COUNT": 2}

    result = Server().spatial_join("t", "j", output_path="/tmp/joined.gpkg")

    assert result == {
        "output": "/tmp/joined.gpkg",
        "method": "first_match",
        "target_features": 3,
        "joined_count": 2,
    }


def test_spatial_join_reports_features_qgis_skipped(plugin_handlers, monkeypatch):
    """#52: under "skip invalid features" the join succeeds with most targets unmatched."""
    from unittest.mock import MagicMock

    layer = MagicMock()
    layer.type.return_value = plugin_handlers.base.LAYER_VECTOR
    layer.featureCount.return_value = 3235
    qgs_project = MagicMock()
    qgs_project.instance.return_value.mapLayer.return_value = layer
    monkeypatch.setattr(plugin_handlers.base, "QgsProject", qgs_project)
    skipped = [f"Feature ({i}) has invalid geometry and has been skipped" for i in range(12)]

    class Server(plugin_handlers.processing.ProcessingHandlers, plugin_handlers.base.HandlerBase):
        LOG_TAG = "test"

        def _run_alg(self, algorithm, parameters, feedback=None, *args, **kwargs):
            # What _ResponsiveFeedback.reportError leaves after 12 skips.
            feedback.errors.extend(skipped[:10])
            feedback.error_count = len(skipped)
            return {"OUTPUT": "/tmp/joined.gpkg", "JOINED_COUNT": 576}

    result = Server().spatial_join("t", "j", method=0, output_path="/tmp/joined.gpkg")

    assert result["joined_count"] == 576
    assert result["warning_count"] == 12
    assert result["warnings"] == skipped[:10]


# --- a leftover output file is not proof of a successful run ------------------


@pytest.fixture
def file_output(processing, monkeypatch, tmp_path):
    """_run_alg with one real output path; the run callable decides what it writes."""
    server, _ = processing
    out = tmp_path / "out.tif"
    monkeypatch.setattr(server, "_output_paths", lambda alg, params: [str(out)])
    monkeypatch.setattr(server, "_missing_outputs", lambda alg, params: [])

    def with_run(writes):
        def run(algorithm, parameters, feedback=None, context=None):
            if writes is not None:
                out.write_bytes(writes)
            return {"OUTPUT": str(out)}

        monkeypatch.setattr(sys.modules["processing"], "run", run)
        return server

    return with_run, out


def test_an_untouched_file_from_an_earlier_run_is_not_success(file_output, plugin_handlers):
    """GDAL failed and reported it only to the feedback; the old file stood in for the output."""
    with_run, out = file_output
    out.write_bytes(b"old")
    stamp = os.stat(out).st_mtime_ns
    server = with_run(writes=None)

    with pytest.raises(plugin_handlers.processing.CommandError, match="unchanged"):
        server._run_alg("gdal:translate", {"OUTPUT": str(out)})
    # The backdating that makes a coarse clock visible does not outlive the check.
    assert os.stat(out).st_mtime_ns == stamp


def test_an_overwritten_output_passes(file_output):
    with_run, out = file_output
    out.write_bytes(b"old")
    server = with_run(writes=b"new and longer")

    assert server._run_alg("gdal:translate", {"OUTPUT": str(out)})["OUTPUT"] == str(out)


def test_a_rewrite_on_a_coarse_clock_passes(file_output, monkeypatch):
    """FAT32 keeps 2 s: a fast rerun writing the same bytes kept the old stamp."""
    with_run, out = file_output
    out.write_bytes(b"old")
    stamp = os.stat(out).st_mtime_ns
    server = with_run(writes=b"old")
    run = sys.modules["processing"].run

    def coarse_run(*args, **kwargs):
        result = run(*args, **kwargs)
        os.utime(out, ns=(stamp, stamp))  # the rewrite lands on the same tick
        return result

    monkeypatch.setattr(sys.modules["processing"], "run", coarse_run)

    assert server._run_alg("gdal:translate", {"OUTPUT": str(out)})["OUTPUT"] == str(out)


def test_a_new_output_passes(file_output):
    with_run, out = file_output
    server = with_run(writes=b"new")

    assert server._run_alg("gdal:translate", {"OUTPUT": str(out)})["OUTPUT"] == str(out)


# --- review fixes ---------------------------------------------------------------


def test_an_output_path_without_extension_is_checked_where_qgis_wrote_it(
    processing, plugin_handlers, monkeypatch, tmp_path
):
    """QGIS writes OUTPUT='<dir>/out' as out.gpkg and says so in the result."""
    server, _ = processing
    declared = str(tmp_path / "out")
    monkeypatch.setattr(server, "_missing_outputs", lambda alg, params: [declared])

    def run(algorithm, parameters, feedback=None, context=None):
        (tmp_path / "out.gpkg").write_bytes(b"written")
        return {"OUTPUT": declared + ".gpkg"}

    monkeypatch.setattr(sys.modules["processing"], "run", run)

    assert server._run_alg("native:centroids", {"OUTPUT": declared})["OUTPUT"].endswith(".gpkg")


def test_a_batch_run_gets_the_whole_remaining_budget(processing, monkeypatch):
    """timeout bounds the batch; a 90 s run under timeout=600 was cancelled at 55 s."""
    server, _ = processing
    budgets = []

    def run_alg(algorithm, params, feedback=None, context=None):
        budgets.append(feedback.budget)
        return {}

    monkeypatch.setattr(server, "_run_alg", run_alg)

    server.execute_processing_batch("native:buffer", [{}], timeout=600)

    assert budgets[0] == pytest.approx(600, abs=1)


def test_loaded_layers_leave_out_what_a_background_job_loaded_meanwhile(
    processing, plugin_handlers, monkeypatch
):
    """The run pumps the event loop, where a finishing job adds its own layers."""
    server, _ = processing
    server._jobs = {"job1": {"state": "running"}}
    run_and_load = sys.modules["processing"].runAndLoadResults

    def run_while_a_job_finishes(*args, **kwargs):
        server._jobs["job1"].update(
            state="succeeded", loaded_layers=[{"id": "job_1", "name": "Job"}]
        )
        return run_and_load(*args, **kwargs)

    monkeypatch.setattr(sys.modules["processing"], "runAndLoadResults", run_while_a_job_finishes)
    _project(
        plugin_handlers,
        monkeypatch,
        {},
        {"new_1": _Layer("Buffered"), "job_1": _Layer("Job")},
    )

    response = server.execute_processing(
        "native:buffer", {"INPUT": "c", "OUTPUT": "TEMPORARY_OUTPUT"}, load_results=True
    )

    assert response["loaded_layers"] == [{"id": "new_1", "name": "Buffered"}]


def _load_and_time_out(plugin_handlers, monkeypatch, raises):
    """A runAndLoadResults whose deadline passes; it either raises or returns, loaded."""

    def run_and_load_results(algorithm, parameters, feedback=None, context=None):
        feedback.timed_out = True
        if raises:
            raise Exception("Processing cancelled")
        return {"OUTPUT": "new_1"}

    monkeypatch.setattr(sys.modules["processing"], "runAndLoadResults", run_and_load_results)
    project = _project(
        plugin_handlers,
        monkeypatch,
        {"old_1": _Layer("cities")},
        {"old_1": _Layer("cities"), "new_1": _Layer("Buffered")},
    )
    project.removeMapLayers.reset_mock()  # the stub project is shared across tests
    return project


def test_a_run_that_returns_after_its_deadline_removes_what_it_loaded(
    processing, plugin_handlers, monkeypatch
):
    """Otherwise the caller reads the timeout as "nothing happened" and a retry loads twice."""
    server, _ = processing
    project = _load_and_time_out(plugin_handlers, monkeypatch, raises=False)

    with pytest.raises(plugin_handlers.processing.CommandError, match="cancelled after"):
        server._run_alg("native:buffer", {"INPUT": "c", "OUTPUT": "TEMPORARY_OUTPUT"}, load=True)

    project.removeMapLayers.assert_called_once_with(["new_1"])


def test_a_run_that_raises_removes_nothing(processing, plugin_handlers, monkeypatch):
    """QGIS loads only after the algorithm returns: a new layer is the user's."""
    server, _ = processing
    project = _load_and_time_out(plugin_handlers, monkeypatch, raises=True)

    with pytest.raises(plugin_handlers.processing.CommandError, match="cancelled after"):
        server._run_alg("native:buffer", {"INPUT": "c", "OUTPUT": "TEMPORARY_OUTPUT"}, load=True)

    project.removeMapLayers.assert_not_called()
