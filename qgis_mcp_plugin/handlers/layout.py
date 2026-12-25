"""Handlers for print layouts, layout items and atlas export."""

import math
import os
import re
from typing import ClassVar

from qgis.core import (
    QgsApplication,
    QgsLayoutExporter,
    QgsLayoutItemMap,
    QgsLayoutPoint,
    QgsLayoutSize,
    QgsPrintLayout,
    QgsProject,
)

from ..compat import LAYOUT_SUCCESS, RENDER_UNIT_POINTS
from ..errors import CommandError
from ..registry import command


class LayoutHandlers:
    """Print layouts, layout items and atlas export."""

    @command
    def list_layouts(self, **kwargs):
        manager = QgsProject.instance().layoutManager()
        layouts = []
        for layout in manager.layouts():
            layouts.append(
                {
                    "name": layout.name(),
                    "page_count": layout.pageCollection().pageCount(),
                }
            )
        return {"layouts": layouts, "count": len(layouts)}

    # format -> (QgsLayoutExporter settings class, exporter method). Named
    # rather than referenced so the attribute lookup happens on the running
    # QGIS, as elsewhere in the plugin; the accepted list is the table's keys.
    _LAYOUT_EXPORTS: ClassVar[dict] = dict(
        {"pdf": ("PdfExportSettings", "exportToPdf"), "svg": ("SvgExportSettings", "exportToSvg")},
        **dict.fromkeys(
            ("png", "jpg", "jpeg", "tif", "tiff", "bmp"),
            ("ImageExportSettings", "exportToImage"),
        ),
    )

    @command
    def export_layout(self, layout_name, path, format=None, dpi=300, **kwargs):
        layout = self._get_layout(layout_name)
        ending = os.path.splitext(path)[1].lstrip(".").lower()
        kinds = self._LAYOUT_EXPORTS
        if format is None:
            format = ending if ending in kinds else "pdf"
        elif ending in kinds and kinds[ending] != kinds.get(format.lower(), kinds[ending]):
            # A PDF called map.png opens in nothing.
            raise CommandError(f"format '{format}' does not match the file name {path}")
        if dpi <= 0:
            raise CommandError(f"dpi must be above 0, got {dpi}")
        exporter = QgsLayoutExporter(layout)
        settings_name, method = self._pick(self._LAYOUT_EXPORTS, format.lower(), "format")
        settings = getattr(QgsLayoutExporter, settings_name)()
        settings.dpi = dpi
        result = getattr(exporter, method)(path, settings)

        if result != LAYOUT_SUCCESS:
            # errorMessage() came after QGIS 3.34.
            reason = getattr(exporter, "errorMessage", str)() or f"nothing was written to {path}"
            raise CommandError(f"Export failed with code: {result}: {reason}")

        return {"ok": True, "path": path}

    @command
    def create_layout(self, name, **kwargs):
        """Create a new print layout."""
        project = QgsProject.instance()
        layout = QgsPrintLayout(project)
        layout.initializeDefaults()
        layout.setName(name)
        # addLayout refuses a duplicate name; ignoring that sent every later
        # item call to the existing layout of that name.
        if not project.layoutManager().addLayout(layout):
            raise CommandError(f"Could not add layout '{name}' (a layout with that name exists?)")
        return {"ok": True, "name": name}

    @command
    def add_layout_map(self, layout_name, x, y, width, height, **kwargs):
        """Add a map item to a print layout."""
        layout = self._get_layout(layout_name)
        map_item = QgsLayoutItemMap(layout)
        map_item.attemptMove(QgsLayoutPoint(x, y))
        map_item.attemptResize(QgsLayoutSize(width, height))
        map_item.zoomToExtent(self.iface.mapCanvas().extent())
        layout.addLayoutItem(map_item)
        return {"ok": True, "uuid": map_item.uuid()}

    # Millimetres, for create_cartography_layout.
    _LAYOUT_GAP = 4
    _TITLE_HEIGHT = 12
    _SUBTITLE_HEIGHT = 8
    _FOOTER_HEIGHT = 16
    _ARROW_SIZE = 15
    _MIN_MAP_SIDE = 40
    _NORTH_ARROW = ":/images/north_arrows/layout_default_north_arrow.svg"

    @command
    def create_cartography_layout(
        self,
        layout_name,
        title=None,
        subtitle=None,
        source=None,
        page_width=297.0,
        page_height=210.0,
        margin=10.0,
        legend_width=60.0,
        **kwargs,
    ):
        """Create a print layout with map, title, legend, scale bar and north arrow.

        The map shows the canvas extent. Sizes are in mm; legend_width=0 leaves the
        legend out. The layout is removed again if any part of it fails.
        """
        page_width = self._millimetres("page_width", page_width)
        page_height = self._millimetres("page_height", page_height)
        margin = self._millimetres("margin", margin)
        legend_width = self._millimetres("legend_width", legend_width)
        gap = self._LAYOUT_GAP
        top = margin
        title_y = top
        top += self._TITLE_HEIGHT if title else 0
        subtitle_y = top
        top += self._SUBTITLE_HEIGHT if subtitle else 0
        footer_y = page_height - margin - self._FOOTER_HEIGHT
        inner_width = page_width - 2 * margin
        map_width = inner_width - (legend_width + gap if legend_width else 0)
        map_height = footer_y - gap - top
        if min(map_width, map_height) < self._MIN_MAP_SIDE:
            raise CommandError(
                f"A {page_width:g} x {page_height:g} mm page leaves {map_width:g} x "
                f"{map_height:g} mm for the map, less than {self._MIN_MAP_SIDE} mm a side. "
                "Use a larger page, or a smaller margin or legend_width (0 = no legend)."
            )

        self.create_layout(layout_name)
        try:
            layout = self._get_layout(layout_name)
            layout.pageCollection().page(0).setPageSize(QgsLayoutSize(page_width, page_height))
            items = {
                "map": self.add_layout_map(layout_name, margin, top, map_width, map_height)["uuid"]
            }
            layout.itemByUuid(items["map"]).setFrameEnabled(True)
            if title:
                items["title"] = self.add_layout_label(
                    layout_name, title, margin, title_y, inner_width, self._TITLE_HEIGHT, 24
                )["uuid"]
            if subtitle:
                items["subtitle"] = self.add_layout_label(
                    layout_name,
                    subtitle,
                    margin,
                    subtitle_y,
                    inner_width,
                    self._SUBTITLE_HEIGHT,
                    14,
                )["uuid"]
            items["north_arrow"] = self.add_layout_picture(
                layout_name,
                self._NORTH_ARROW,
                margin + map_width - self._ARROW_SIZE - 2,
                top + 2,
                self._ARROW_SIZE,
                self._ARROW_SIZE,
            )["uuid"]
            # Linked, so it turns with the map.
            layout.itemByUuid(items["north_arrow"]).setLinkedMap(layout.itemByUuid(items["map"]))
            items["scalebar"] = self.add_layout_scalebar(
                layout_name, items["map"], margin, footer_y, map_width / 2, self._FOOTER_HEIGHT
            )["uuid"]
            if source:
                source_x = margin + map_width / 2 + gap
                items["source"] = self.add_layout_label(
                    layout_name,
                    source,
                    source_x,
                    footer_y,
                    page_width - margin - source_x,
                    self._FOOTER_HEIGHT,
                    8,
                )["uuid"]
            warnings = []
            if legend_width:
                items["legend"] = self.add_layout_legend(
                    layout_name,
                    items["map"],
                    margin + map_width + gap,
                    top,
                    legend_width,
                    map_height,
                )["uuid"]
                warnings = self._legend_overflow(
                    layout.itemByUuid(items["legend"]), legend_width, map_height
                )
        except Exception:
            self.remove_layout(layout_name)
            raise
        return {
            "ok": True,
            "name": layout_name,
            "page": {"width": page_width, "height": page_height},
            "items": items,
            **({"warnings": warnings, "warning_count": len(warnings)} if warnings else {}),
        }

    @staticmethod
    def _millimetres(name, value):
        """*value* as a finite size: QGIS takes nan and inf and makes a broken page."""
        try:
            size = float(value)
        except (TypeError, ValueError, OverflowError):
            size = math.nan
        if isinstance(value, bool) or not math.isfinite(size) or size < 0:
            raise CommandError(f"{name} must be a number of mm, 0 or more, got {value!r}")
        return size

    @staticmethod
    def _legend_overflow(legend, width, height):
        """A legend grows to fit its entries: say so when it will outgrow its place.

        The item only takes its real size when it is painted, so ask the renderer.
        """
        from qgis.core import QgsLayoutUtils, QgsLegendRenderer

        context = QgsLayoutUtils.createRenderContextForLayout(legend.layout(), None)
        size = QgsLegendRenderer(legend.model(), legend.legendSettings()).minimumSize(context)
        if size.width() <= width + 0.5 and size.height() <= height + 0.5:
            return []
        return [
            f"The legend needs {size.width():.0f} x {size.height():.0f} mm but has {width:g} x "
            f"{height:.0f} mm, so it runs over its place or off the page. Use a larger page or "
            "legend_width, or fewer or shorter layer names."
        ]

    def _get_layout(self, layout_name):
        """Get a print layout by name or raise."""
        layout = QgsProject.instance().layoutManager().layoutByName(layout_name)
        if not layout:
            raise CommandError(f"Layout not found: {layout_name}")
        return layout

    def _find_layout_map(self, layout, map_item_id=None):
        """The map item with id/uuid *map_item_id*, else the first map item.

        An explicit id that matches nothing raises: falling back to the first
        map linked the legend or scale bar to a map the caller did not name.
        """
        maps = [it for it in layout.items() if isinstance(it, QgsLayoutItemMap)]
        if map_item_id:
            for m in maps:
                if m.id() == map_item_id or m.uuid() == map_item_id:
                    return m
            raise CommandError(f"Map item not found in layout: {map_item_id}")
        return maps[0] if maps else None

    def _largest_layout_map(self, layout, area_of):
        """The map item with the largest *area_of(item)*, ties going to the first.

        A better default than the first map item for tools that inspect what a
        layout shows: insets and locator maps often come first in item order.
        """
        maps = [it for it in layout.items() if isinstance(it, QgsLayoutItemMap)]
        return max(maps, key=area_of) if maps else None

    @command
    def get_layout_info(self, layout_name, **kwargs):
        """List items in a print layout (type, id, position, size)."""
        layout = self._get_layout(layout_name)
        items = []
        for item in layout.items():
            if not hasattr(item, "uuid"):
                continue
            try:
                pos = item.positionWithUnits()
                size = item.sizeWithUnits()
                x, y = pos.x(), pos.y()
                w, h = size.width(), size.height()
            except Exception:
                x = y = w = h = None
            items.append(
                {
                    "id": item.id(),
                    "uuid": item.uuid(),
                    "type": type(item).__name__,
                    "x": x,
                    "y": y,
                    "width": w,
                    "height": h,
                }
            )
        return {
            "layout": layout_name,
            "items": items,
            "count": len(items),
            "page_count": layout.pageCollection().pageCount(),
        }

    @staticmethod
    def _style_label(label, color, font_size):
        """Set a layout label's colour and size through the current API.

        QGIS 4 deprecates setFontColor()/font()/setFont() on QgsLayoutItemLabel
        in favour of a QgsTextFormat, and each call logs a DeprecationWarning
        with a traceback into the user's QGIS log. setTextFormat() arrived in
        3.24, below the plugin's 3.28 minimum, but the old path is kept as a
        fallback rather than assuming: a missing method here would take out
        every layout label.
        """
        text_format = getattr(label, "textFormat", None)
        if text_format is not None and hasattr(label, "setTextFormat"):
            fmt = text_format()
            fmt.setColor(color)
            fmt.setSize(float(font_size))
            fmt.setSizeUnit(RENDER_UNIT_POINTS)
            label.setTextFormat(fmt)
            return
        label.setFontColor(color)
        font = label.font()
        font.setPointSize(int(font_size))
        label.setFont(font)

    @command
    def add_layout_label(
        self,
        layout_name,
        text,
        x=10,
        y=10,
        width=100,
        height=20,
        font_size=12,
        color="#000000",
        **kwargs,
    ):
        """Add a text label to a print layout. Supports [% expression %] in text."""
        from qgis.core import QgsLayoutItemLabel

        layout = self._get_layout(layout_name)
        label = QgsLayoutItemLabel(layout)
        label.setText(text)
        self._style_label(label, self._parse_color(color), font_size)
        layout.addLayoutItem(label)
        label.attemptMove(QgsLayoutPoint(x, y))
        label.attemptResize(QgsLayoutSize(width, height))
        return {"ok": True, "uuid": label.uuid()}

    @command
    def add_layout_legend(
        self,
        layout_name,
        map_item_id=None,
        x=10,
        y=10,
        width=80,
        height=100,
        title="Legend",
        **kwargs,
    ):
        """Add a legend to a print layout, linked to a map item."""
        from qgis.core import QgsLayoutItemLegend

        layout = self._get_layout(layout_name)
        legend = QgsLayoutItemLegend(layout)
        legend.setTitle(title)
        map_item = self._find_layout_map(layout, map_item_id)
        if map_item:
            legend.setLinkedMap(map_item)
        layout.addLayoutItem(legend)
        legend.attemptMove(QgsLayoutPoint(x, y))
        legend.attemptResize(QgsLayoutSize(width, height))
        return {"ok": True, "uuid": legend.uuid()}

    @command
    def add_layout_scalebar(
        self,
        layout_name,
        map_item_id=None,
        x=10,
        y=180,
        width=80,
        height=20,
        style="Single Box",
        **kwargs,
    ):
        """Add a scale bar to a print layout, linked to a map item."""
        from qgis.core import QgsLayoutItemScaleBar

        layout = self._get_layout(layout_name)
        bar = QgsLayoutItemScaleBar(layout)
        bar.setStyle(style)
        if bar.style() != style:  # an unknown name is ignored
            known = sorted(QgsApplication.scaleBarRendererRegistry().renderers())
            raise CommandError(f"Unknown scale bar style: {style!r}. Use one of {known}")
        map_item = self._find_layout_map(layout, map_item_id)
        if map_item:
            bar.setLinkedMap(map_item)
        bar.applyDefaultSize()
        layout.addLayoutItem(bar)
        bar.attemptMove(QgsLayoutPoint(x, y))
        bar.attemptResize(QgsLayoutSize(width, height))
        return {"ok": True, "uuid": bar.uuid()}

    @command
    def add_layout_picture(self, layout_name, path, x=10, y=10, width=30, height=30, **kwargs):
        """Add a picture/SVG (logo, north arrow) to a print layout."""
        from qgis.core import QgsLayoutItemPicture

        layout = self._get_layout(layout_name)
        pic = QgsLayoutItemPicture(layout)
        pic.setPicturePath(path)
        if pic.isMissingImage():
            raise CommandError(f"No readable picture at {path} (give its full path)")
        layout.addLayoutItem(pic)
        pic.attemptMove(QgsLayoutPoint(x, y))
        pic.attemptResize(QgsLayoutSize(width, height))
        return {"ok": True, "uuid": pic.uuid()}

    @command
    def add_layout_table(
        self,
        layout_name,
        layer_id,
        x=10,
        y=10,
        width=180,
        height=80,
        max_rows=20,
        **kwargs,
    ):
        """Add an attribute table for a vector layer to a print layout."""
        from qgis.core import QgsLayoutFrame, QgsLayoutItemAttributeTable

        layer = self._get_vector_layer(layer_id)
        layout = self._get_layout(layout_name)
        table = QgsLayoutItemAttributeTable.create(layout)
        table.setVectorLayer(layer)
        table.setMaximumNumberOfFeatures(int(max_rows))
        layout.addMultiFrame(table)
        frame = QgsLayoutFrame(layout, table)
        frame.attemptMove(QgsLayoutPoint(x, y))
        frame.attemptResize(QgsLayoutSize(width, height))
        table.addFrame(frame)
        return {"ok": True, "uuid": frame.uuid()}

    @command
    def configure_atlas(
        self,
        layout_name,
        coverage_layer,
        enabled=True,
        page_name_expression=None,
        filter_expression=None,
        sort_expression=None,
        **kwargs,
    ):
        """Configure the atlas of a print layout (coverage layer, filter, sort)."""
        layer = self._get_vector_layer(coverage_layer)
        layout = self._get_layout(layout_name)
        # Before any setter: a bad filter used to leave the atlas half-configured
        # (enabled, new coverage layer, filtering on) behind the error.
        if filter_expression:
            self._check_filter_expression(layer, filter_expression)
        for expression in (page_name_expression, sort_expression):
            if expression:
                self._check_filter_expression(layer, expression)
        atlas = layout.atlas()
        atlas.setEnabled(bool(enabled))
        atlas.setCoverageLayer(layer)
        if page_name_expression:
            atlas.setPageNameExpression(page_name_expression)
        # Set on every call: a reconfigure without a filter or sort used to
        # keep the previous call's, and count reflected it.
        atlas.setFilterFeatures(bool(filter_expression))
        atlas.setSortFeatures(bool(sort_expression))
        if filter_expression:
            # Returns (ok, error); a syntax error otherwise left count 0 and ok.
            ok, error = atlas.setFilterExpression(filter_expression)
            if not ok:
                raise CommandError(f"Atlas filter expression error: {error}")
        if sort_expression:
            atlas.setSortExpression(sort_expression)
        atlas.updateFeatures()
        return {
            "ok": True,
            "coverage_layer": layer.name(),
            "enabled": bool(enabled),
            "count": atlas.count(),
        }

    @command
    def export_atlas(self, layout_name, output_path, format="pdf", dpi=300, **kwargs):
        """Export an atlas: single multi-page PDF, or one image file per feature."""

        layout = self._get_layout(layout_name)
        atlas = layout.atlas()
        if not atlas.enabled():
            raise CommandError("Atlas not enabled; call configure_atlas first")
        # QGIS fails an empty atlas with an empty error string.
        if not atlas.updateFeatures():
            raise CommandError(
                "Atlas has no features: the coverage layer is empty or the filter matches none"
            )
        fmt = format.lower()
        if fmt == "pdf":
            settings = QgsLayoutExporter.PdfExportSettings()
            settings.dpi = dpi
            result, error = QgsLayoutExporter.exportToPdf(atlas, output_path, settings)
        elif fmt in ("png", "jpg", "jpeg", "tif", "tiff"):
            os.makedirs(output_path, exist_ok=True)
            settings = QgsLayoutExporter.ImageExportSettings()
            settings.dpi = dpi
            # Files are <output_path>/<layout name>_<n>.<ext>. The name is the
            # user's own ("Map / North" is fine in QGIS), so make it a file
            # name: a separator in it wrote outside output_path, or failed.
            stem = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", layout_name).strip().lstrip(".")
            base = os.path.join(output_path, stem or "atlas")
            result, error = QgsLayoutExporter.exportToImage(atlas, base, fmt, settings)
        else:
            raise CommandError(f"Unsupported atlas format: {format}")
        if result != LAYOUT_SUCCESS:
            raise CommandError(f"Atlas export failed: {error}")
        return {"ok": True, "output": output_path, "count": atlas.count()}

    @command
    def remove_layout(self, layout_name, **kwargs):
        """Remove a print layout from the project."""
        layout = self._get_layout(layout_name)
        QgsProject.instance().layoutManager().removeLayout(layout)
        return {"ok": True, "removed": layout_name}
