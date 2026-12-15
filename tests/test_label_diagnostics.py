"""Unit tests for get_label_diagnostics (plugin handler, MCP granular & compound tools)."""

from types import SimpleNamespace
from typing import ClassVar
from unittest.mock import AsyncMock, MagicMock

import pytest
from conftest import make_ctx
from mcp_compat import connect

from qgis_mcp.compound_tools import FastMCP, register_compound_tools
from qgis_mcp.protocol import TIMEOUT_LONG
from qgis_mcp.server import get_label_diagnostics


class FakeSize:
    def __init__(self, w, h):
        self._w, self._h = w, h

    def width(self):
        return self._w

    def height(self):
        return self._h


class FakeLabelingSettings:
    def __init__(self, flags=None):
        self._flags = set(flags or ())

    def setFlag(self, flag, enabled=True):
        if enabled:
            self._flags.add(flag)
        else:
            self._flags.discard(flag)

    def testFlag(self, flag):
        return flag in self._flags


class FakeMapSettings:
    """Mimics QgsMapSettings, including value-copy labelingEngineSettings()."""

    def __init__(self, other=None):
        if other is not None:
            self._layers = list(other._layers)
            self._extent = other._extent
            self._size = FakeSize(other._size.width(), other._size.height())
            self._dpi = other._dpi
            self._dpr = other._dpr
            self._les = FakeLabelingSettings(other._les._flags)
            self._crs = other._crs
            self._tc = other._tc
            self._flags = dict(other._flags)
        else:
            self._layers = []
            self._extent = None
            self._size = FakeSize(800, 600)
            self._dpi = 96.0
            self._dpr = 1.0
            self._les = FakeLabelingSettings()
            self._crs = None
            self._tc = None
            self._flags = {}

    def setFlag(self, flag, enabled=True):
        self._flags[flag] = enabled

    def testFlag(self, flag):
        return self._flags.get(flag, False)

    def layers(self):
        return list(self._layers)

    def setLayers(self, layers):
        self._layers = list(layers)

    def setExtent(self, extent):
        self._extent = extent

    def hasValidSettings(self):
        return True

    def outputSize(self):
        return self._size

    def setOutputSize(self, size):
        self._size = size

    def outputDpi(self):
        return self._dpi

    def setOutputDpi(self, dpi):
        self._dpi = dpi

    def setDevicePixelRatio(self, dpr):
        self._dpr = dpr

    def destinationCrs(self):
        return self._crs

    def setDestinationCrs(self, crs):
        self._crs = crs

    def setTransformContext(self, tc):
        self._tc = tc

    def labelingEngineSettings(self):
        # Always return a copy (just like PyQGIS) so mutating without
        # calling setLabelingEngineSettings() is caught by tests.
        return FakeLabelingSettings(self._les._flags)

    def setLabelingEngineSettings(self, les):
        self._les = FakeLabelingSettings(les._flags)


class FakeLayer:
    def __init__(self, layer_id, name):
        self._id = layer_id
        self._name = name

    def id(self):
        return self._id

    def name(self):
        return self._name


def _label(layer_id, feature_id, text, *, unplaced=False, diagram=False):
    return SimpleNamespace(
        layerID=layer_id,
        featureId=feature_id,
        labelText=text,
        isUnplaced=unplaced,
        isDiagram=diagram,
    )


class FakeEventLoop:
    def quit(self):
        pass

    def exec(self):
        pass


class FakeRenderJob:
    state: ClassVar[dict] = {}

    def __init__(self, ms):
        self.ms = ms
        self.cancelled = False
        self._callbacks = []
        self.finished = SimpleNamespace(connect=lambda cb: self._callbacks.append(cb))
        self.state["jobs"].append(self)

    def start(self):
        if not self.state["timed_out"]:
            for cb in self._callbacks:
                cb()

    def isActive(self):
        # Finished inside start() unless the render is made to time out.
        return self.state["timed_out"]

    def cancelWithoutBlocking(self):
        self.cancelled = True

    def waitForFinished(self):
        pass

    def takeLabelingResults(self):
        if not self.ms.labelingEngineSettings().testFlag(128):
            return SimpleNamespace(
                allLabels=lambda: [lbl for lbl in self.state["labels"] if not lbl.isUnplaced]
            )
        return SimpleNamespace(allLabels=lambda: list(self.state["labels"]))

    def errors(self):
        return list(self.state["errors"])


class FakeTimer:
    state: ClassVar[dict] = {}

    def __init__(self):
        self._cbs = []
        self.timeout = SimpleNamespace(connect=lambda cb: self._cbs.append(cb))

    def setSingleShot(self, _flag):
        pass

    def start(self, _ms):
        if self.state["timed_out"]:
            for cb in self._cbs:
                cb()

    def stop(self):
        pass


class FakeConverter:
    state: ClassVar[dict] = {}

    def __init__(self):
        self._dpi = 96.0

    def setDpi(self, dpi):
        self._dpi = dpi
        self.state["converter_dpis"].append(dpi)

    def convert(self, size_mm, _unit):
        return FakeSize(size_mm.width() / 25.4 * self._dpi, size_mm.height() / 25.4 * self._dpi)


@pytest.fixture
def diag_env(plugin_handlers, monkeypatch):
    """CanvasHandlers + LayoutHandlers + HandlerBase wired to fake QGIS render jobs."""
    h = plugin_handlers
    cmod, lmod, bmod = h.canvas, h.layout, h.base

    layers = {
        "poi": FakeLayer("poi", "Points of Interest"),
        "loc": FakeLayer("loc", "Localities"),
    }

    project = MagicMock()
    project.mapLayer.side_effect = lambda lid: layers.get(lid)
    qgs_project = MagicMock(**{"instance.return_value": project})
    for mod in (cmod, lmod, bmod):
        monkeypatch.setattr(mod, "QgsProject", qgs_project)

    monkeypatch.setattr(cmod, "QgsMapSettings", FakeMapSettings)
    monkeypatch.setattr(cmod, "QSize", FakeSize)
    monkeypatch.setattr(cmod, "QSizeF", FakeSize)
    monkeypatch.setattr(cmod, "LABELING_COLLECT_UNPLACED", 128)
    monkeypatch.setattr(cmod, "LAYOUT_UNIT_PIXELS", 7)
    monkeypatch.setattr(cmod, "MAP_FORCE_VECTOR_OUTPUT", 16)

    state = {"labels": [], "errors": [], "jobs": [], "timed_out": False, "converter_dpis": []}
    for cls in (FakeRenderJob, FakeTimer, FakeConverter):
        monkeypatch.setattr(cls, "state", state)
    monkeypatch.setattr(cmod, "QgsMapRendererParallelJob", FakeRenderJob)
    monkeypatch.setattr(cmod, "QTimer", FakeTimer)
    monkeypatch.setattr(cmod, "QEventLoop", FakeEventLoop)
    monkeypatch.setattr(cmod, "QgsLayoutMeasurementConverter", FakeConverter)

    live_ms = FakeMapSettings()
    live_ms.setLayers([layers["poi"], layers["loc"]])
    live_ms.setOutputSize(FakeSize(1916, 952))
    live_ms.setOutputDpi(161.49)
    live_ms.setDevicePixelRatio(2.0)

    class Server(cmod.CanvasHandlers, lmod.LayoutHandlers, bmod.HandlerBase):
        iface = MagicMock()

    server = Server()
    server.iface.mapCanvas.return_value.mapSettings.return_value = live_ms
    server.iface.mapCanvas.return_value.extent.return_value = "canvas-extent"

    return SimpleNamespace(
        server=server,
        project=project,
        live_ms=live_ms,
        layers=layers,
        state=state,
        CommandError=bmod.CommandError,
        LayerNotFound=bmod.LayerNotFound,
        lmod=lmod,
    )


def test_canvas_mode_preserves_live_dpi_and_reports_unplaced(diag_env):
    diag_env.state["labels"] = [
        _label("poi", 1, "Station", unplaced=False),
        _label("poi", 2, "Museum", unplaced=True),
        _label("loc", 10, "Downtown", unplaced=False),
        _label("poi", 3, "Chart", unplaced=True, diagram=True),  # skipped
    ]

    result = diag_env.server.get_label_diagnostics()

    assert result["source"] == "canvas"
    assert result["dpi"] == 161.49
    assert result["truncated"] is False
    assert "placed" not in result
    assert result["layers"] == [
        {"layer_id": "poi", "name": "Points of Interest", "placed": 1, "unplaced": 1},
        {"layer_id": "loc", "name": "Localities", "placed": 1, "unplaced": 0},
    ]
    assert result["unplaced"] == [{"layer_id": "poi", "feature_id": 2, "text": "Museum"}]

    # Live canvas settings were never mutated.
    assert not diag_env.live_ms.labelingEngineSettings().testFlag(128)
    job = diag_env.state["jobs"][-1]
    assert job.ms.labelingEngineSettings().testFlag(128)
    assert job.ms._dpr == 1
    assert (job.ms.outputSize().width(), job.ms.outputSize().height()) == (1916, 952)


def test_canvas_mode_dpi_override_scales_output_size_proportionally(diag_env):
    diag_env.live_ms.setOutputSize(FakeSize(1000, 500))
    diag_env.live_ms.setOutputDpi(100.0)

    result = diag_env.server.get_label_diagnostics(dpi=300)

    assert result["dpi"] == 300
    job = diag_env.state["jobs"][-1]
    assert job.ms.outputDpi() == 300.0
    assert (job.ms.outputSize().width(), job.ms.outputSize().height()) == (3000, 1500)


def test_canvas_mode_with_width_and_height_matches_render_map(diag_env):
    result = diag_env.server.get_label_diagnostics(width=800, height=600)

    assert result["dpi"] == 96
    job = diag_env.state["jobs"][-1]
    assert (job.ms.outputSize().width(), job.ms.outputSize().height()) == (800, 600)
    assert job.ms.outputDpi() == 96.0


def test_layout_mode_converts_size_to_pixels_and_uses_layout_dpi(diag_env, monkeypatch):
    captured = {}

    class FakeMapItem:
        def __init__(self, item_id, w_mm, h_mm):
            self._id = item_id
            self._size = FakeSize(w_mm, h_mm)

        def id(self):
            return self._id

        def uuid(self):
            return f"uuid-{self._id}"

        def extent(self):
            return "layout-extent"

        def sizeWithUnits(self):
            return self._size

        def mapSettings(self, extent, size_px, dpi, include_layers):
            captured["args"] = (extent, size_px.width(), size_px.height(), dpi, include_layers)
            ms = FakeMapSettings()
            ms.setLayers([diag_env.layers["poi"], diag_env.layers["loc"]])
            ms.setOutputDpi(dpi)
            return ms

    monkeypatch.setattr(diag_env.lmod, "QgsLayoutItemMap", FakeMapItem)
    layout = MagicMock()
    layout.items.return_value = [FakeMapItem("main_map", 180.0, 140.0)]
    layout.renderContext.return_value.dpi.return_value = 300.0
    diag_env.project.layoutManager.return_value.layoutByName.return_value = layout

    diag_env.state["labels"] = [_label("poi", 7, "Harbor", unplaced=True)]
    result = diag_env.server.get_label_diagnostics(layout_name="A2 Map")

    assert result["source"] == "layout"
    assert result["layout"] == "A2 Map"
    assert result["map_item_id"] == "main_map"
    assert result["dpi"] == 300
    assert diag_env.state["converter_dpis"] == [300.0]
    extent, w_px, h_px, dpi, include_layers = captured["args"]
    assert extent == "layout-extent"
    assert round(w_px) == round(180.0 / 25.4 * 300.0)
    assert round(h_px) == round(140.0 / 25.4 * 300.0)
    assert dpi == 300.0
    assert include_layers is True


class FakeLayoutMap:
    """A layout map item whose mapSettings() forces vector output, like QGIS."""

    def __init__(self, item_id, w_mm, h_mm, layers):
        self._id = item_id
        self._size = FakeSize(w_mm, h_mm)
        self._layers = layers

    def id(self):
        return self._id

    def uuid(self):
        return f"uuid-{self._id}"

    def extent(self):
        return f"{self._id}-extent"

    def sizeWithUnits(self):
        return self._size

    def mapSettings(self, extent, size_px, dpi, include_layers):
        ms = FakeMapSettings()
        ms.setLayers(self._layers)
        ms.setExtent(extent)
        ms.setOutputDpi(dpi)
        ms.setFlag(16, True)  # ForceVectorOutput
        return ms


def _multi_map_layout(diag_env, monkeypatch):
    """A layout whose first map item is a small inset, as in many printed maps."""
    monkeypatch.setattr(diag_env.lmod, "QgsLayoutItemMap", FakeLayoutMap)
    layers = [diag_env.layers["poi"], diag_env.layers["loc"]]
    layout = MagicMock()
    layout.items.return_value = [
        "not-a-map",
        FakeLayoutMap("inset", 60.0, 60.0, layers),
        FakeLayoutMap("main_map", 400.0, 300.0, layers),
        FakeLayoutMap("locator", 80.0, 90.0, layers),
    ]
    layout.renderContext.return_value.dpi.return_value = 300.0
    diag_env.project.layoutManager.return_value.layoutByName.return_value = layout


def test_layout_mode_defaults_to_largest_map_not_first(diag_env, monkeypatch):
    _multi_map_layout(diag_env, monkeypatch)

    result = diag_env.server.get_label_diagnostics(layout_name="A2 Map")

    assert result["map_item_id"] == "main_map"
    assert diag_env.state["jobs"][-1].ms._extent == "main_map-extent"


def test_layout_mode_explicit_map_item_id_still_wins(diag_env, monkeypatch):
    _multi_map_layout(diag_env, monkeypatch)

    result = diag_env.server.get_label_diagnostics(layout_name="A2 Map", map_item_id="inset")

    assert result["map_item_id"] == "inset"
    assert diag_env.state["jobs"][-1].ms._extent == "inset-extent"


def test_layout_mode_clears_force_vector_output(diag_env, monkeypatch):
    # The parallel render job ignores ForceVectorOutput and logs a warning on
    # every call, so the diagnostics copy must not carry it.
    _multi_map_layout(diag_env, monkeypatch)

    diag_env.server.get_label_diagnostics(layout_name="A2 Map")

    assert diag_env.state["jobs"][-1].ms.testFlag(16) is False


def test_layer_ids_filters_results_without_removing_layers_from_render(diag_env):
    diag_env.state["labels"] = [
        _label("poi", 1, "Station", unplaced=True),
        _label("loc", 2, "Town", unplaced=True),
    ]

    result = diag_env.server.get_label_diagnostics(layer_ids=["poi"])

    # Both layers stayed in the render so cross-layer collisions still happen.
    rendered_ids = [lyr.id() for lyr in diag_env.state["jobs"][-1].ms.layers()]
    assert rendered_ids == ["poi", "loc"]
    assert [entry["layer_id"] for entry in result["layers"]] == ["poi"]
    assert result["unplaced"] == [{"layer_id": "poi", "feature_id": 1, "text": "Station"}]


def test_include_placed_and_limit_truncation(diag_env):
    diag_env.state["labels"] = [
        _label("poi", 1, "A", unplaced=True),
        _label("poi", 2, "B", unplaced=True),
        _label("poi", 3, "C", unplaced=True),
        _label("poi", 4, "D", unplaced=False),
        _label("poi", 5, "E", unplaced=False),
    ]

    result = diag_env.server.get_label_diagnostics(include_placed=True, limit=2)

    assert len(result["unplaced"]) == 2
    assert len(result["placed"]) == 2
    assert result["truncated"] is True
    assert result["layers"] == [
        {"layer_id": "poi", "name": "Points of Interest", "placed": 2, "unplaced": 3}
    ]


def test_validation_errors_and_timeout(diag_env, monkeypatch):
    with pytest.raises(diag_env.CommandError, match="map_item_id requires layout_name"):
        diag_env.server.get_label_diagnostics(map_item_id="main")

    with pytest.raises(diag_env.CommandError, match="width and height only apply to canvas"):
        diag_env.server.get_label_diagnostics(layout_name="L", width=800, height=600)

    with pytest.raises(diag_env.CommandError, match="provided together"):
        diag_env.server.get_label_diagnostics(width=800)

    with pytest.raises(diag_env.CommandError, match="between 1 and 2400"):
        diag_env.server.get_label_diagnostics(dpi=0)

    with pytest.raises(diag_env.CommandError, match="non-negative"):
        diag_env.server.get_label_diagnostics(limit=-1)

    with pytest.raises(diag_env.LayerNotFound):
        diag_env.server.get_label_diagnostics(layer_ids=["no_such_layer"])

    # Layout with no map items.
    layout = MagicMock()
    layout.items.return_value = []
    diag_env.project.layoutManager.return_value.layoutByName.return_value = layout
    with pytest.raises(diag_env.CommandError, match="has no map items"):
        diag_env.server.get_label_diagnostics(layout_name="Empty")

    # Render timeout cancels the job and raises a clean CommandError.
    diag_env.state["timed_out"] = True
    with pytest.raises(diag_env.CommandError, match="Render timed out"):
        diag_env.server.get_label_diagnostics()
    assert diag_env.state["jobs"][-1].cancelled is True


@pytest.mark.asyncio
async def test_mcp_get_label_diagnostics_forwards_params_and_uses_long_timeout(mock_connection):
    expected = {
        "source": "layout",
        "dpi": 300,
        "layers": [],
        "unplaced": [],
        "truncated": False,
    }
    mock_connection.returns(expected)
    ctx = make_ctx()

    result = await get_label_diagnostics(
        ctx,
        layout_name="A2",
        map_item_id="map1",
        dpi=300,
        layer_ids=["poi"],
        include_placed=True,
        limit=50,
    )

    assert result == expected
    ctx.info.assert_awaited_once()
    mock_connection.send_command.assert_called_once_with(
        "get_label_diagnostics",
        {
            "include_placed": True,
            "limit": 50,
            "layout_name": "A2",
            "map_item_id": "map1",
            "dpi": 300,
            "layer_ids": ["poi"],
        },
        timeout=TIMEOUT_LONG,
    )


@pytest.mark.asyncio
async def test_compound_render_label_diagnostics_dispatches_and_rejects_typos():
    send = AsyncMock(
        return_value={
            "source": "canvas",
            "dpi": 96,
            "layers": [],
            "unplaced": [],
            "truncated": False,
        }
    )
    mcp = FastMCP("label-diag-compound")
    register_compound_tools(mcp, _send=send, _confirm_destructive=AsyncMock(return_value=True))

    async with connect(mcp) as client:
        await client.call_tool(
            "render",
            {
                "action": "label_diagnostics",
                "params": {"layout_name": "Map", "dpi": 150, "include_placed": True, "limit": 25},
            },
        )
        cmd, payload = send.call_args[0][:2]
        assert cmd == "get_label_diagnostics"
        assert payload == {
            "layout_name": "Map",
            "dpi": 150,
            "include_placed": True,
            "limit": 25,
        }
        assert send.call_args.kwargs["timeout"] == TIMEOUT_LONG

        # Unknown parameter must be rejected instead of silently ignored.
        res = await client.call_tool(
            "render",
            {"action": "label_diagnostics", "params": {"bogus": 1}},
        )
        assert res.isError if hasattr(res, "isError") else res.is_error
        assert "bogus" in res.content[0].text


# --- Image size ceiling: QGIS allocates the whole image up front ---


def test_explicit_size_past_the_ceiling_is_refused_before_rendering(diag_env):
    with pytest.raises(diag_env.CommandError, match=r"100000 x 600 px.*8192"):
        diag_env.server.get_label_diagnostics(width=100000, height=600)
    assert diag_env.state["jobs"] == []


def test_a_dpi_that_scales_the_canvas_past_the_ceiling_is_refused(diag_env):
    diag_env.live_ms.setOutputSize(FakeSize(1916, 952))
    diag_env.live_ms.setOutputDpi(96.0)
    # 2400 / 96 = 25x: 47900 x 23800 px.
    with pytest.raises(diag_env.CommandError, match=r"2400 dpi.*lower dpi"):
        diag_env.server.get_label_diagnostics(dpi=2400)
    assert diag_env.state["jobs"] == []


def test_the_read_cap_lowers_the_ceiling(diag_env):
    diag_env.server._read_caps = (None, 1000)
    with pytest.raises(diag_env.CommandError, match="QGIS_MCP_MAX_IMAGE_SIDE"):
        diag_env.server.get_label_diagnostics()  # the live canvas is 1916 px wide
    assert diag_env.server.get_label_diagnostics(width=1000, height=800)["source"] == "canvas"


@pytest.mark.parametrize(
    "size", [{"width": 100000}, {"height": 9000}, {"width": "800"}, {"width": 0}]
)
def test_render_map_refuses_bad_or_oversized_sizes_before_rendering(diag_env, size):
    with pytest.raises(diag_env.CommandError):
        diag_env.server.render_map_base64(**size)
    assert diag_env.state["jobs"] == []


def test_a_canvas_screenshot_past_the_limit_is_scaled_down_not_refused(
    diag_env, plugin_handlers, monkeypatch
):
    encoded = MagicMock()
    encoded.data.return_value = b"png"
    monkeypatch.setattr(plugin_handlers.canvas, "QByteArray", lambda: encoded)
    monkeypatch.setattr(plugin_handlers.canvas, "QBuffer", MagicMock())
    diag_env.server._read_caps = (None, 1000)
    grab = MagicMock()
    grab.width.return_value, grab.height.return_value = 3832, 1904
    small = MagicMock()
    small.width.return_value, small.height.return_value = 1000, 497
    small.save.return_value = True
    grab.scaled.return_value = small
    diag_env.server.iface.mapCanvas.return_value.grab.return_value = grab

    result = diag_env.server.get_canvas_screenshot()

    assert grab.scaled.call_args.args[:2] == (1000, 1000)
    assert (result["width"], result["height"]) == (1000, 497)
