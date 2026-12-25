"""Handlers for the map canvas: extent, scale, rendering and screenshots."""

import base64
import contextlib
import os
import secrets
import tempfile

from qgis.core import (
    QgsCoordinateReferenceSystem,
    QgsCoordinateTransform,
    QgsCsException,
    QgsLayoutExporter,
    QgsLayoutMeasurementConverter,
    QgsLayoutPoint,
    QgsLayoutSize,
    QgsMapRendererParallelJob,
    QgsMapSettings,
    QgsPointXY,
    QgsPrintLayout,
    QgsProject,
    QgsRectangle,
    QgsVectorSimplifyMethod,
)
from qgis.PyQt.QtCore import QBuffer, QByteArray, QEventLoop, QSize, QSizeF, QTimer
from qgis.PyQt.QtGui import QColor, QImage
from qgis.PyQt.QtWidgets import QApplication

from ..compat import (
    IODEVICE_WRITEONLY,
    KEEP_ASPECT_RATIO,
    LABELING_COLLECT_UNPLACED,
    LAYOUT_SUCCESS,
    LAYOUT_UNIT_PIXELS,
    MAP_FORCE_VECTOR_OUTPUT,
    SIMPLIFY_ANTIALIAS,
    SIMPLIFY_GEOMETRY,
    SMOOTH_TRANSFORMATION,
)
from ..errors import CommandError
from ..registry import command
from ..wire import image_side_limit, image_size_refusal


class CanvasHandlers:
    """Map canvas extent, scale, rendering and screenshots."""

    @command
    def get_canvas_extent(self, **kwargs):
        canvas = self.iface.mapCanvas()
        extent = canvas.extent()
        crs = canvas.mapSettings().destinationCrs()
        return {
            "xmin": extent.xMinimum(),
            "ymin": extent.yMinimum(),
            "xmax": extent.xMaximum(),
            "ymax": extent.yMaximum(),
            "crs": crs.authid(),
            "width": canvas.width(),
            "height": canvas.height(),
        }

    @command
    def set_canvas_extent(self, xmin, ymin, xmax, ymax, crs=None, **kwargs):
        canvas = self.iface.mapCanvas()
        rect = QgsRectangle(xmin, ymin, xmax, ymax)
        dst_crs = canvas.mapSettings().destinationCrs()
        response = {}

        if crs:
            src_crs = QgsCoordinateReferenceSystem(crs)
            # An invalid CRS makes an invalid transform, which returns the box
            # unchanged: degrees were applied as map units without a word.
            if not src_crs.isValid():
                raise CommandError(f"Invalid CRS: {crs}")
            if src_crs != dst_crs:
                transform = QgsCoordinateTransform(src_crs, dst_crs, QgsProject.instance())
                try:
                    crossing = transform.transformBoundingBox(rect, handle180Crossover=True)
                    rect = transform.transformBoundingBox(rect)
                except QgsCsException as e:
                    raise CommandError(
                        f"Cannot transform the box to {dst_crs.authid()}: {e}"
                    ) from e
                if crossing.xMinimum() > crossing.xMaximum():
                    # One canvas extent cannot wrap; it spans the long way round.
                    response["warning"] = (
                        "The box crosses the antimeridian; the canvas extent spans "
                        "the full longitude range between its edges instead."
                    )

        # QGIS ignores such an extent, and the reply said it was applied.
        if rect.isEmpty() or not rect.isFinite():
            raise CommandError("The extent has no width or no height: give a larger box")
        canvas.setExtent(rect)
        canvas.refresh()
        response["extent"] = [rect.xMinimum(), rect.yMinimum(), rect.xMaximum(), rect.yMaximum()]
        response["crs"] = dst_crs.authid()
        return response

    _RENDER_TIMEOUT = 55  # seconds (below MCP's 60s TIMEOUT_LONG)

    def _clone_canvas_settings(self):
        """Clone the live canvas QgsMapSettings without mutating it.

        Reproduces what the user sees: visible layers only, canvas/custom draw
        order, destination CRS, transform context, labeling, style overrides and
        temporal state. Rebuilding from QgsProject.mapLayers() renders hidden
        layers in registry order and can cover overlays (issue #21).
        """
        canvas = self.iface.mapCanvas()
        src = canvas.mapSettings()
        try:
            ms = QgsMapSettings(src)  # copy constructor (preferred)
        except Exception:
            # Fallback if the copy constructor is unavailable on this QGIS:
            # at minimum honour visibility, draw order, CRS and transform.
            ms = QgsMapSettings()
            ms.setLayers(src.layers())
            ms.setDestinationCrs(src.destinationCrs())
            ms.setTransformContext(QgsProject.instance().transformContext())
        ms.setExtent(canvas.extent())
        return ms

    def _run_render_job(self, map_settings):
        """Run a QgsMapRendererParallelJob with a non-blocking timeout."""
        # Settings QGIS can't render (no extent yet, or no output size: a canvas
        # that has never been drawn) make the job finish inside start(), so its
        # finished signal fires before loop.exec() and the loop then waited out
        # the whole timeout, on every call.
        if not map_settings.hasValidSettings():
            raise CommandError(
                "Nothing to render: the map has no valid extent or size yet. "
                "Zoom to a layer or set the canvas extent first."
            )
        render = QgsMapRendererParallelJob(map_settings)

        # Use QEventLoop + QTimer for non-blocking wait with timeout.
        # Keeps Qt event loop alive and allows cancellation.
        loop = QEventLoop()
        timed_out = []
        render.finished.connect(loop.quit)

        timeout_timer = QTimer()
        timeout_timer.setSingleShot(True)
        timeout_timer.timeout.connect(lambda: (timed_out.append(True), loop.quit()))
        timeout_timer.start(self._RENDER_TIMEOUT * 1000)

        render.start()
        # A job can still finish inside start(); waiting on the loop would then
        # last until the timeout.
        if render.isActive():
            loop.exec()

        timeout_timer.stop()
        if timed_out:
            render.cancelWithoutBlocking()
            render.waitForFinished()
            message = f"Render timed out after {self._RENDER_TIMEOUT}s"
            # A layer whose server wants a password has QGIS ask the user for it.
            dialog = QApplication.activeModalWidget()
            if dialog is not None:
                message += f": QGIS is waiting for an answer in its '{dialog.windowTitle()}' window"
            raise CommandError(message)
        return render

    def _image_side_limit(self):
        return image_side_limit(getattr(self, "_read_caps", (None, None)))

    def _check_image_size(self, what, width, height, hint=""):
        """Refuse a render whose image would be larger than the side limit allows."""
        refusal = image_size_refusal(what, width, height, self._image_side_limit(), hint)
        if refusal:
            raise CommandError(refusal)

    @staticmethod
    def _pixel_size(name, value):
        if isinstance(value, bool) or not isinstance(value, int) or value < 1:
            raise CommandError(f"{name} must be a whole number of pixels above 0, got {value!r}")
        return value

    @command
    def render_map_base64(self, width=800, height=600, path=None, **kwargs):
        """Render the map and return base64-encoded PNG data."""
        width = self._pixel_size("width", width)
        height = self._pixel_size("height", height)
        self._check_image_size("The render", width, height)
        try:
            ms = self._clone_canvas_settings()
            ms.setOutputSize(QSize(width, height))
            # The canvas's settings carry the screen's pixel ratio: on a 2x
            # display an 800x600 request came back 1600x1200.
            ms.setDevicePixelRatio(1)
            ms.setBackgroundColor(QColor(255, 255, 255))
            ms.setOutputDpi(96)

            # Enable geometry simplification (matches QGIS canvas defaults).
            # Skips sub-pixel vertices - critical for large datasets at small scales.
            simplify = QgsVectorSimplifyMethod()
            simplify.setSimplifyHints(SIMPLIFY_GEOMETRY | SIMPLIFY_ANTIALIAS)
            simplify.setThreshold(1.0)  # 1 pixel
            simplify.setForceLocalOptimization(True)
            ms.setSimplifyMethod(simplify)

            render = self._run_render_job(ms)
            img = render.renderedImage()

            if path and not img.save(path):
                raise CommandError(f"Failed to write image to {path}")

            ba = QByteArray()
            buf = QBuffer(ba)
            buf.open(IODEVICE_WRITEONLY)
            if not img.save(buf, "PNG"):
                raise CommandError("Failed to encode the rendered map as PNG")
            buf.close()
            b64 = base64.b64encode(bytes(ba)).decode("utf-8")

            response = {
                "base64_data": b64,
                "mime_type": "image/png",
                "width": width,
                "height": height,
            }
            # A layer that failed to draw (broken WMS, moved file) leaves a blank
            # area in an image that otherwise looks like a successful render.
            errors = [f"{e.layerID}: {e.message}" for e in render.errors()]
            if errors:
                response["warnings"] = errors
            return response

        except CommandError:
            raise  # the render timeout above - don't re-wrap a deliberate message
        except Exception as e:
            raise CommandError(f"Render error: {e!s}") from e

    def _layout_map_settings(self, layout_name, map_item_id, dpi):
        """Build QgsMapSettings for a print layout map item at *dpi*."""
        layout = self._get_layout(layout_name)
        map_item = self._find_layout_map(layout, map_item_id)
        if map_item is None:
            raise CommandError(f"Layout '{layout_name}' has no map items")

        if dpi is None:
            layout_dpi = layout.renderContext().dpi()
            resolved_dpi = float(layout_dpi) if layout_dpi and layout_dpi > 0 else 300.0
        else:
            resolved_dpi = self._validate_dpi(dpi)

        if LAYOUT_UNIT_PIXELS is None:
            raise CommandError("Layout pixel unit enum is not available on this QGIS build")
        converter = QgsLayoutMeasurementConverter()
        converter.setDpi(resolved_dpi)

        def px_size_of(item):
            return converter.convert(item.sizeWithUnits(), LAYOUT_UNIT_PIXELS)

        def px_area_of(item):
            size = px_size_of(item)
            return size.width() * size.height()

        if not map_item_id:
            # The first map item is often an inset or locator map; the
            # largest one is the map the caller most likely means.
            map_item = self._largest_layout_map(layout, px_area_of)

        px_size = px_size_of(map_item)
        self._check_image_size(
            f"Layout map {map_item.id() or '(unnamed)'!s} at {self._format_dpi(resolved_dpi)} dpi",
            px_size.width(),
            px_size.height(),
            "Pass a lower dpi.",
        )
        ms = map_item.mapSettings(
            map_item.extent(),
            QSizeF(px_size.width(), px_size.height()),
            resolved_dpi,
            True,
        )
        # mapSettings() forces vector output (meant for PDF/SVG export). The
        # parallel render job ignores that flag and logs a warning on every
        # call; label placement does not depend on it, so clear it.
        if MAP_FORCE_VECTOR_OUTPUT is not None:
            ms.setFlag(MAP_FORCE_VECTOR_OUTPUT, False)
        return ms, resolved_dpi, map_item

    def _canvas_diagnostic_settings(self, dpi, width, height):
        """Build QgsMapSettings for canvas label diagnostics without shifting scale."""
        if (width is None) != (height is None):
            raise CommandError("width and height must be provided together")

        ms = self._clone_canvas_settings()
        ms.setDevicePixelRatio(1)

        if width is not None:
            w, h = int(width), int(height)
            if w <= 0 or h <= 0:
                raise CommandError("width and height must be positive integers")
            self._check_image_size("The diagnostic render", w, h)
            ms.setOutputSize(QSize(w, h))
            resolved_dpi = 96.0 if dpi is None else self._validate_dpi(dpi)
            ms.setOutputDpi(resolved_dpi)
            return ms, resolved_dpi

        src_dpi = float(ms.outputDpi()) if ms.outputDpi() and ms.outputDpi() > 0 else 96.0
        if dpi is None:
            resolved_dpi = src_dpi
            src_size = ms.outputSize()
            # Screen-sized, so only a read cap can make this too large.
            self._check_image_size(
                "The live canvas",
                src_size.width(),
                src_size.height(),
                "Pass a smaller width and height.",
            )
            ms.setOutputDpi(resolved_dpi)
        else:
            resolved_dpi = self._validate_dpi(dpi)
            # Keep the canvas's physical scale intact when changing DPI; only
            # bumping outputDpi on fixed pixels shrinks the physical viewport
            # and changes scale-dependent labeling.
            scale_ratio = resolved_dpi / src_dpi
            src_size = ms.outputSize()
            new_w = max(1, round(src_size.width() * scale_ratio))
            new_h = max(1, round(src_size.height() * scale_ratio))
            self._check_image_size(
                f"The canvas at {self._format_dpi(resolved_dpi)} dpi",
                new_w,
                new_h,
                "Pass a lower dpi.",
            )
            ms.setOutputSize(QSize(new_w, new_h))
            ms.setOutputDpi(resolved_dpi)
        return ms, resolved_dpi

    @staticmethod
    def _validate_dpi(dpi):
        try:
            val = float(dpi)
        except (TypeError, ValueError) as e:
            raise CommandError(f"Invalid dpi: {dpi!r}") from e
        if val <= 0 or val > 2400:
            raise CommandError(f"dpi must be between 1 and 2400, got {dpi!r}")
        return val

    @staticmethod
    def _format_dpi(dpi):
        return int(dpi) if float(dpi).is_integer() else round(float(dpi), 2)

    def _resolve_diagnostic_filters(
        self, layout_name, map_item_id, width, height, layer_ids, limit
    ):
        """Validate get_label_diagnostics parameters and return (limit, allowed_layers)."""
        if layout_name is None and map_item_id is not None:
            raise CommandError("map_item_id requires layout_name")
        if layout_name is not None and (width is not None or height is not None):
            raise CommandError("width and height only apply to canvas mode (layout_name is None)")

        try:
            if isinstance(limit, bool):
                raise ValueError("bool")
            parsed_limit = int(limit)
        except (TypeError, ValueError) as e:
            raise CommandError(f"Invalid limit: {limit!r}") from e
        if parsed_limit < 0:
            raise CommandError("limit must be non-negative")

        allowed_layers = None
        if layer_ids is not None:
            if isinstance(layer_ids, str) or not isinstance(layer_ids, (list, tuple)):
                raise CommandError("layer_ids must be a list of layer IDs")
            for lid in layer_ids:
                self._layer(lid)
            allowed_layers = set(layer_ids)
        return parsed_limit, allowed_layers

    @staticmethod
    def _summarize_label_results(all_labels, ms, allowed_layers, include_placed, limit):
        """Aggregate placed/unplaced label positions by layer and cap lists by *limit*."""
        # Filter results after rendering rather than removing layers from
        # mapSettings: other layers still compete for space and act as obstacles.
        counts = {}
        unplaced_all = []
        placed_all = []
        for pos in all_labels:
            if getattr(pos, "isDiagram", False):
                continue
            lid = pos.layerID
            if allowed_layers is not None and lid not in allowed_layers:
                continue
            bucket = counts.setdefault(lid, {"placed": 0, "unplaced": 0})
            entry = {
                "layer_id": lid,
                "feature_id": int(pos.featureId),
                "text": pos.labelText,
            }
            if pos.isUnplaced:
                bucket["unplaced"] += 1
                unplaced_all.append(entry)
            else:
                bucket["placed"] += 1
                if include_placed:
                    placed_all.append(entry)

        project = QgsProject.instance()
        ordered_ids = [lyr.id() for lyr in ms.layers() if lyr.id() in counts]
        for lid in counts:
            if lid not in ordered_ids:
                ordered_ids.append(lid)

        layers_summary = []
        for lid in ordered_ids:
            layer = project.mapLayer(lid)
            layers_summary.append(
                {
                    "layer_id": lid,
                    "name": layer.name() if layer is not None else lid,
                    "placed": counts[lid]["placed"],
                    "unplaced": counts[lid]["unplaced"],
                }
            )

        unplaced = unplaced_all[:limit]
        truncated = len(unplaced_all) > limit
        placed = None
        if include_placed:
            placed = placed_all[:limit]
            truncated = truncated or len(placed_all) > limit
        return layers_summary, unplaced, placed, truncated

    @command
    def get_label_diagnostics(
        self,
        layout_name=None,
        map_item_id=None,
        dpi=None,
        width=None,
        height=None,
        layer_ids=None,
        include_placed=False,
        limit=100,
        **kwargs,
    ):
        """Report placed and unplaced (dropped) labels for the canvas or a print layout."""
        if LABELING_COLLECT_UNPLACED is None:
            raise CommandError("CollectUnplacedLabels flag is not available on this QGIS build")

        parsed_limit, allowed_layers = self._resolve_diagnostic_filters(
            layout_name, map_item_id, width, height, layer_ids, limit
        )

        try:
            map_item = None
            if layout_name is not None:
                ms, resolved_dpi, map_item = self._layout_map_settings(
                    layout_name, map_item_id, dpi
                )
                source = "layout"
            else:
                ms, resolved_dpi = self._canvas_diagnostic_settings(dpi, width, height)
                source = "canvas"

            # labelingEngineSettings() returns a value copy, so assign it back.
            les = ms.labelingEngineSettings()
            les.setFlag(LABELING_COLLECT_UNPLACED, True)
            ms.setLabelingEngineSettings(les)

            render = self._run_render_job(ms)
            labeling_results = render.takeLabelingResults()
            all_labels = labeling_results.allLabels() if labeling_results is not None else []
        except CommandError:
            raise
        except Exception as e:
            raise CommandError(f"Label diagnostics error: {e!s}") from e

        layers_summary, unplaced, placed, truncated = self._summarize_label_results(
            all_labels, ms, allowed_layers, include_placed, parsed_limit
        )

        response = {
            "source": source,
            "dpi": self._format_dpi(resolved_dpi),
            "layers": layers_summary,
            "unplaced": unplaced,
            "truncated": truncated,
        }
        if layout_name is not None:
            response["layout"] = layout_name
            response["map_item_id"] = map_item.id() or map_item.uuid()
        if placed is not None:
            response["placed"] = placed

        errors = [f"{e.layerID}: {e.message}" for e in render.errors()]
        if errors:
            response["warnings"] = errors
        return response

    @command
    def get_canvas_screenshot(self, **kwargs):
        """Grab the current map canvas as a fast screenshot (no re-render)."""
        canvas = self.iface.mapCanvas()
        pixmap = canvas.grab()
        # No size to ask for here, so a grab larger than the limit (a HiDPI
        # screen, a read cap) is scaled down to fit rather than refused, as a
        # left-out render_map size gets the cap.
        limit = self._image_side_limit()
        if pixmap.width() > limit or pixmap.height() > limit:
            pixmap = pixmap.scaled(limit, limit, KEEP_ASPECT_RATIO, SMOOTH_TRANSFORMATION)
        ba = QByteArray()
        buf = QBuffer(ba)
        buf.open(IODEVICE_WRITEONLY)
        if not pixmap.save(buf, "PNG"):
            raise CommandError("Failed to encode the canvas grab as PNG")
        buf.close()
        b64 = base64.b64encode(ba.data()).decode("ascii")
        return {
            "base64_data": b64,
            "mime_type": "image/png",
            "width": pixmap.width(),
            "height": pixmap.height(),
        }

    @command
    def get_3d_screenshot(
        self, view_index=0, dpi=96, pitch=None, distance=None, heading=None, **kwargs
    ):
        """Capture an open 3D Map View as a PNG image.

        The 3D map view is an OpenGL ``QWindow`` that ``QWidget.grab()`` cannot
        read, so this reuses the open view's scene settings + camera pose and
        renders them through a print layout's 3D map item (whose offscreen 3D
        engine runs in C++). Requires a 3D map view to be open
        (View > 3D Map Views > New 3D Map View).

        Optional ``pitch`` (0 = straight down / top-down, 90 = horizontal /
        edge-on; ~45 is a balanced oblique), ``heading`` (compass degrees), and
        ``distance`` (metres) override the captured camera angle without changing
        the live view.
        """
        view_index = int(view_index)
        dpi = max(10, min(int(dpi), 600))  # clamp: bound render cost / memory use
        try:
            from qgis._3d import Qgs3DMapSettings, QgsLayoutItem3DMap
        except ImportError as e:
            raise CommandError(
                f"3D support is unavailable in this QGIS build (qgis._3d import failed: {e})"
            ) from e

        views = self.iface.mapCanvases3D()
        if not views:
            raise CommandError(
                "No 3D map view is open. Open one via "
                "View > 3D Map Views > New 3D Map View, frame your scene, then retry."
            )
        if view_index < 0 or view_index >= len(views):
            raise CommandError(
                f"view_index {view_index} out of range (open 3D views: {len(views)})"
            )
        canvas3d = views[view_index]

        # Clone the scene settings (copy constructor) so the live view is never
        # mutated or shared, and snapshot its current camera pose.
        map_settings = Qgs3DMapSettings(canvas3d.mapSettings())
        pose = canvas3d.cameraController().cameraPose()

        # Optional camera overrides - applied only to this captured copy, so the
        # live 3D view is left untouched.
        if pitch is not None:
            pose.setPitchAngle(max(0.0, min(float(pitch), 90.0)))
        if heading is not None:
            pose.setHeadingAngle(float(heading) % 360.0)
        if distance is not None and float(distance) > 0:
            pose.setDistanceFromCenterPoint(float(distance))

        # Match the output image to the 3D view's aspect ratio.
        size = canvas3d.size()
        view_w = max(1, size.width())
        view_h = max(1, size.height())
        # The longer side is 200 mm, whatever the aspect ratio: fixing the width
        # made a tall, narrow view a page metres high (94000 px at 600 dpi).
        if view_w >= view_h:
            page_w, page_h = 200.0, 200.0 * view_h / view_w
        else:
            page_w, page_h = 200.0 * view_w / view_h, 200.0
        px_per_mm = dpi / 25.4
        self._check_image_size(
            f"The 3D view at {dpi} dpi",
            round(page_w * px_per_mm),
            round(page_h * px_per_mm),
            "Pass a lower dpi.",
        )

        layout = QgsPrintLayout(QgsProject.instance())
        layout.initializeDefaults()
        layout.pageCollection().page(0).setPageSize(QgsLayoutSize(page_w, page_h))

        item = QgsLayoutItem3DMap(layout)
        item.attemptMove(QgsLayoutPoint(0, 0))
        item.attemptResize(QgsLayoutSize(page_w, page_h))
        item.setMapSettings(map_settings)
        item.setCameraPose(pose)
        layout.addLayoutItem(item)

        tmp = os.path.join(tempfile.gettempdir(), f"mcp_3d_{secrets.token_hex(6)}.png")
        try:
            exporter = QgsLayoutExporter(layout)
            export_settings = QgsLayoutExporter.ImageExportSettings()
            export_settings.dpi = dpi
            result = exporter.exportToImage(tmp, export_settings)
            if int(result) != int(LAYOUT_SUCCESS) or not os.path.exists(tmp):
                reason = getattr(exporter, "errorMessage", str)()  # not in QGIS 3.34
                detail = f": {reason}" if reason else ""
                raise CommandError(f"3D layout export failed (export code {int(result)}){detail}")
            with open(tmp, "rb") as fh:
                data = fh.read()
        finally:
            with contextlib.suppress(Exception):
                os.remove(tmp)

        img = QImage()
        img.loadFromData(data, "PNG")
        return {
            "base64_data": base64.b64encode(data).decode("ascii"),
            "mime_type": "image/png",
            "width": img.width(),
            "height": img.height(),
            "view_index": view_index,
            "open_3d_views": len(views),
        }

    @command
    def transform_coordinates(
        self, source_crs, target_crs, point=None, points=None, bbox=None, **kwargs
    ):
        """Transform coordinates between coordinate reference systems."""
        src = QgsCoordinateReferenceSystem(source_crs)
        dst = QgsCoordinateReferenceSystem(target_crs)
        if not src.isValid():
            raise CommandError(f"Invalid source CRS: {source_crs}")
        if not dst.isValid():
            raise CommandError(f"Invalid target CRS: {target_crs}")

        xform = QgsCoordinateTransform(src, dst, QgsProject.instance())
        try:
            return self._transform_coordinates(xform, source_crs, target_crs, point, points, bbox)
        except QgsCsException as e:
            # A coordinate outside what the CRS can express is the caller's input,
            # not a plugin defect.
            raise CommandError(f"Cannot transform to {target_crs}: {e}") from e

    @staticmethod
    def _transform_coordinates(xform, source_crs, target_crs, point, points, bbox):
        if not (point or points or bbox):
            raise CommandError("Pass point, points or bbox")
        result = {"source_crs": source_crs, "target_crs": target_crs}

        if point:
            pt = xform.transform(QgsPointXY(point["x"], point["y"]))
            result["point"] = {"x": pt.x(), "y": pt.y()}

        if points:
            transformed = []
            for p in points:
                pt = xform.transform(QgsPointXY(p["x"], p["y"]))
                transformed.append({"x": pt.x(), "y": pt.y()})
            result["points"] = transformed

        if bbox:
            rect = QgsRectangle(bbox["xmin"], bbox["ymin"], bbox["xmax"], bbox["ymax"])
            # Without the crossover handling a box spanning 180 deg came back
            # spanning the other ~350 deg of longitude. With it, a crossing box
            # comes back with xmin > xmax, which is flagged rather than hidden.
            transformed_rect = xform.transformBoundingBox(rect, handle180Crossover=True)
            result["bbox"] = {
                "xmin": transformed_rect.xMinimum(),
                "ymin": transformed_rect.yMinimum(),
                "xmax": transformed_rect.xMaximum(),
                "ymax": transformed_rect.yMaximum(),
            }
            result["crosses_antimeridian"] = (
                transformed_rect.xMinimum() > transformed_rect.xMaximum()
            )

        return result

    @command
    def get_canvas_scale(self, **kwargs):
        """Get map canvas scale, rotation, and magnification."""
        canvas = self.iface.mapCanvas()
        return {
            "scale": canvas.scale(),
            "rotation": canvas.rotation(),
            "magnification": canvas.magnificationFactor(),
        }

    @command
    def set_canvas_scale(self, scale=None, rotation=None, **kwargs):
        """Set map canvas scale and/or rotation."""
        canvas = self.iface.mapCanvas()
        if scale is not None and not scale > 0:
            raise CommandError(f"scale must be above 0 (25000 for 1:25000), got {scale}")
        if scale is not None:
            canvas.zoomScale(scale)
        if rotation is not None:
            canvas.setRotation(rotation)
        canvas.refresh()
        return {
            "ok": True,
            "scale": canvas.scale(),
            "rotation": canvas.rotation(),
        }
