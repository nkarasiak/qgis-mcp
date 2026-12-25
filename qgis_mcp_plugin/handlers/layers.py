"""Handlers that add, remove, inspect and configure map layers.

Layer *content* (features, fields, expressions) lives in ``features``; layer
*symbology* lives in ``style``.
"""

import fnmatch
import os
import re
import tempfile
from typing import ClassVar
from urllib.parse import quote

from qgis.core import (
    QgsCoordinateReferenceSystem,
    QgsLayerTreeGroup,
    QgsLayerTreeLayer,
    QgsMapLayerStyle,
    QgsMessageLog,
    QgsProject,
    QgsRasterLayer,
    QgsVectorLayer,
    QgsVectorLayerJoinInfo,
)
from qgis.PyQt.QtXml import QDomDocument

from ..compat import (
    LAYER_RASTER,
    LAYER_VECTOR,
    MSG_INFO,
    MSG_WARNING,
    RASTER_ALPHA_BAND,
    RASTER_STATS_ALL,
)
from ..errors import CommandError
from ..registry import command
from ..wire import zip_strict

_TRUE = ("true", "1", "yes", "on")
_FALSE = ("false", "0", "no", "off")


def _to_bool(value):
    """Parse a boolean the MCP tool may send as a string.

    ``bool("false")`` is True, so the value has to be read, not truthiness-tested.
    """
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    if text in _TRUE:
        return True
    if text in _FALSE:
        return False
    raise CommandError(f"Not a boolean: {value!r}. Use true or false")


def _opacity(value):
    """An opacity from 0 to 1; QGIS stores 50 as given."""
    opacity = float(value)
    if not 0 <= opacity <= 1:
        raise CommandError(f"opacity must be from 0 to 1, got {value}")
    return opacity


# Options QGIS itself takes after an XYZ url ("...png&zmax=19&zmin=0"). Any other
# "&name=" belongs to the url.
_XYZ_OPTION = (
    r"(?:zmin|zmax|referer|authcfg|username|password|tilePixelRatio|interpretation"
    r"|http-header:[^=&]*)="
)


class LayerHandlers:
    """Adding, removing, inspecting and configuring map layers."""

    def _add_layer(self, path, name, provider, layer_class, kind):
        """Load *path* with *layer_class*, add it to the project and log it."""
        if provider.strip().lower() == "virtual":
            self._check_virtual_uri(path)
        # A postgres (or other database) source with a stale password would
        # open the modal credentials dialog inside the constructor (#37).
        with self._quiet_credentials():
            layer = layer_class(path, name or os.path.basename(path), provider)
        if not layer.isValid():
            raise CommandError(f"Layer is not valid: {path}{self._load_error(layer)}")

        QgsProject.instance().addMapLayer(layer)
        QgsMessageLog.logMessage(f"{kind} layer added: {layer.name()}", self.LOG_TAG, MSG_INFO)
        return layer

    @staticmethod
    def _with_crs(layer, response):
        """Add the layer's CRS to *response*, warning when it has none.

        A file without a .prj loads valid with no CRS, and depending on the
        user's settings QGIS may then assume the project CRS - every later
        coordinate and measurement rests on that guess.
        """
        response["crs"] = layer.crs().authid()
        if layer.isSpatial() and not layer.crs().isValid():
            response["warning"] = (
                "The layer has no CRS (missing .prj or georeferencing); set one with "
                "set_layer_crs before trusting coordinates or measurements"
            )
        return response

    @command
    def add_vector_layer(self, path, name=None, provider="ogr", **kwargs):
        layer = self._add_layer(path, name, provider, QgsVectorLayer, "Vector")
        response = {
            "id": layer.id(),
            "name": layer.name(),
            "type": self._get_layer_type(layer),
            "feature_count": layer.featureCount(),
        }
        if provider == "ogr" and "|" not in path and os.path.isfile(path):
            # OGR opens the first layer of a file that holds several.
            names = self._sublayer_names(path)
            if len(names) > 1:
                response["file_layers"] = names
                response["note"] = (
                    f"The file holds {len(names)} layers and the first was loaded; "
                    "add another with path '<file>|layername=<name>'"
                )
        return self._with_crs(layer, response)

    @command
    def add_raster_layer(self, path, name=None, provider="gdal", **kwargs):
        layer = self._add_layer(path, name, provider, QgsRasterLayer, "Raster")
        return self._with_crs(
            layer,
            {
                "id": layer.id(),
                "name": layer.name(),
                "type": "raster",
                "width": layer.width(),
                "height": layer.height(),
            },
        )

    @staticmethod
    def _feature_count(layer):
        """The layer's feature count, None when its data source could not be opened.

        Asking would make the provider connect again, see _require_available().
        """
        return layer.featureCount() if layer.isValid() else None

    @command
    def get_layers(self, limit=50, offset=0, **kwargs):
        project = QgsProject.instance()
        all_layers = list(project.mapLayers().items())
        total_count = len(all_layers)
        if offset < 0:
            raise CommandError(f"offset must be 0 or more, got {offset}")
        page_end = offset + limit if limit >= 0 else None  # -1: all of them
        page = all_layers[offset:page_end]

        layers = []
        for layer_id, layer in page:
            layer_info = {
                "id": layer_id,
                "name": layer.name(),
                "type": self._get_layer_type(layer),
                "visible": self._is_visible(project, layer_id),
            }

            if layer.type() == LAYER_VECTOR:
                layer_info.update(
                    {
                        "feature_count": self._feature_count(layer),
                        "geometry_type": layer.geometryType(),
                    }
                )
            elif layer.type() == LAYER_RASTER:
                layer_info.update({"width": layer.width(), "height": layer.height()})

            layers.append(layer_info)

        return {"layers": layers, "total_count": total_count, "offset": offset, "limit": limit}

    @command
    def remove_layer(self, layer_id, **kwargs):
        layer = self._layer(layer_id)
        self._refuse_while_jobs_run("remove this layer", layer)
        layer_name = layer.name()
        QgsProject.instance().removeMapLayer(layer_id)
        QgsMessageLog.logMessage(f"Layer removed: {layer_name}", self.LOG_TAG, MSG_INFO)
        return {"ok": True}

    @command
    def zoom_to_layer(self, layer_id, **kwargs):
        layer = self._layer(layer_id)
        if self._extent_dict(layer)["xmin"] is None:
            raise CommandError(f"'{layer.name()}' has no features, so no extent to zoom to")
        self.iface.setActiveLayer(layer)
        self.iface.zoomToActiveLayer()
        return {"ok": True}

    @command
    def set_layer_visibility(self, layer_id, visible, **kwargs):
        self._layer(layer_id)  # existence check, standard "not found" message
        tree_layer = QgsProject.instance().layerTreeRoot().findLayer(layer_id)
        if tree_layer is None:
            raise CommandError(f"Layer not found in layer tree: {layer_id}")

        tree_layer.setItemVisibilityChecked(visible)
        # Phase 1B: Stripped layer_id, return only visible state
        response = {"visible": visible}
        if visible and not tree_layer.isVisible():
            response["warning"] = "The layer is in a hidden group, so the map does not show it"
        return response

    @command
    def get_raster_info(self, layer_id, **kwargs):
        layer = self._get_raster_layer(layer_id)

        dp = layer.dataProvider()
        extent = layer.extent()

        # Phase 1B: Stripped layer_id, name
        info = {
            "width": layer.width(),
            "height": layer.height(),
            "band_count": layer.bandCount(),
            "crs": layer.crs().authid(),
            "extent": {
                "xmin": extent.xMinimum(),
                "ymin": extent.yMinimum(),
                "xmax": extent.xMaximum(),
                "ymax": extent.yMaximum(),
            },
            "bands": [],
        }

        for band in range(1, layer.bandCount() + 1):
            band_info = {"band": band}
            try:
                stats = dp.bandStatistics(band, RASTER_STATS_ALL)
                # Web tiles have none: min and max stay at their start values.
                if stats.minimumValue <= stats.maximumValue:
                    band_info.update(
                        {
                            "min": stats.minimumValue,
                            "max": stats.maximumValue,
                            "mean": stats.mean,
                            "stdev": stats.stdDev,
                        }
                    )
            except Exception as e:
                QgsMessageLog.logMessage(
                    f"Could not compute stats for band {band}: {e}", self.LOG_TAG, MSG_WARNING
                )
            # The source nodata value only excludes pixels from the statistics
            # when QGIS is set to use it; reporting it unconditionally implied
            # nodata pixels were excluded when they were counted as data.
            if dp.sourceHasNoDataValue(band):
                band_info["nodata"] = dp.sourceNoDataValue(band)
                band_info["nodata_used"] = bool(dp.useSourceNoDataValue(band))
            user_ranges = [[r.min(), r.max()] for r in dp.userNoDataValues(band)]
            if user_ranges:
                band_info["user_nodata"] = user_ranges
            scale, offset = dp.bandScale(band), dp.bandOffset(band)
            if (scale, offset) != (1.0, 0.0):
                # Statistics come back scaled; the nodata value is the raw one.
                band_info.update({"scale": scale, "offset": offset})
                band_info["note"] = "min/max/mean/stdev are scaled; nodata is the raw stored value"
            info["bands"].append(band_info)

        return info

    @command
    def get_layer_info(self, layer_id, **kwargs):
        layer = self._layer(layer_id)

        info = {
            "id": layer.id(),
            "name": layer.name(),
            "type": self._get_layer_type(layer),
            "crs": layer.crs().authid(),
            "extent": self._extent_dict(layer),
            # A database or web source can carry its password inline.
            "source": self._redact_uri(layer.source()),
            "provider": layer.providerType(),
            "is_valid": layer.isValid(),
        }

        if layer.type() == LAYER_VECTOR:
            info["feature_count"] = self._feature_count(layer)
            info["geometry_type"] = layer.geometryType()
            info["fields"] = [
                {"name": f.name(), "type": f.typeName(), "length": f.length()}
                for f in layer.fields()
            ]
        elif layer.type() == LAYER_RASTER:
            info["width"] = layer.width()
            info["height"] = layer.height()
            info["band_count"] = layer.bandCount()

        return info

    @command
    def get_layer_schema(self, layer_id, **kwargs):
        layer = self._get_vector_layer(layer_id)

        # Phase 1B: Stripped layer_id, layer_name
        return {
            "geometry_type": layer.geometryType(),
            "crs": layer.crs().authid(),
            "fields": [
                {
                    "name": f.name(),
                    "type": f.typeName(),
                    "length": f.length(),
                    "precision": f.precision(),
                    "is_numeric": f.isNumeric(),
                }
                for f in layer.fields()
            ],
        }

    @command
    def find_layer(self, name_pattern, **kwargs):
        project = QgsProject.instance()
        matches = []
        pattern_lower = name_pattern.lower()
        for layer_id, layer in project.mapLayers().items():
            name_lower = layer.name().lower()
            if fnmatch.fnmatch(name_lower, pattern_lower) or pattern_lower in name_lower:
                matches.append(
                    {
                        "id": layer_id,
                        "name": layer.name(),
                        "type": self._get_layer_type(layer),
                    }
                )
        return {"layers": matches, "count": len(matches)}

    @command
    def create_memory_layer(self, name, geometry_type, crs="EPSG:4326", fields=None, **kwargs):
        layer_crs = self._parse_crs(crs) if crs else None
        names = set()
        types = []
        parts = []
        for i, f in enumerate(fields or []):
            if not f.get("name") or not f.get("type"):
                raise CommandError(f"Field {i}: expected 'name' and 'type', got {f}")
            if f["name"] in names:
                raise CommandError(f"Field {i}: there is already a field named {f['name']!r}")
            names.add(f["name"])
            field_type = "double" if str(f["type"]).lower() == "float" else str(f["type"])
            types.append(field_type)
            # Quoted, or "R&D" ends at the "&" and "x#1" at the "#".
            parts.append(f"field={quote(str(f['name']), safe='')}:{field_type}")

        if layer_crs is not None and layer_crs.authid():
            parts.insert(0, f"crs={layer_crs.authid()}")
        uri = f"{geometry_type}?{'&'.join(parts)}"
        layer = QgsVectorLayer(uri, name, "memory")
        if not layer.isValid():
            raise CommandError(f"Failed to create memory layer: {uri}")
        for field, field_type in zip_strict(layer.fields(), types):
            # An unknown type becomes a string field without a word.
            base = re.split(r"[(\[]", field_type)[0].strip().lower()
            if field.typeName() == "string" and base not in ("string", "str", "varchar"):
                raise CommandError(
                    f"Unknown type {field_type!r} for field '{field.name()}'. Use string, "
                    "integer, int8, double, boolean, date, time, datetime, binary or map"
                )
        if layer_crs is not None:
            layer.setCrs(layer_crs)

        QgsProject.instance().addMapLayer(layer)
        return {
            "id": layer.id(),
            "name": layer.name(),
            "type": self._get_layer_type(layer),
            "feature_count": 0,
        }

    @command
    def duplicate_layer(self, layer_id, new_name=None, **kwargs):
        """Duplicate a layer (with its style) under a new name."""
        project = QgsProject.instance()
        layer = self._require_available(self._layer(layer_id))
        clone = layer.clone()
        clone.setName(new_name or f"{layer.name()} copy")
        project.addMapLayer(clone)
        return {"ok": True, "output_layer_id": clone.id(), "name": clone.name()}

    @command
    def set_layer_order(self, layer_ids, **kwargs):
        """Reorder layer tree nodes (top to bottom); tree order is draw order.

        Listed layers are rearranged into the given order within their common
        parent; unlisted siblings keep their slots. Deliberately does NOT use
        QGIS's custom draw order - that freezes a snapshot list, so any layer
        added afterwards would silently draw behind everything; any existing
        custom order is cleared for the same reason.
        """
        project = QgsProject.instance()
        root = project.layerTreeRoot()
        nodes = []
        # A repeated id took the slot of another layer, which left the project.
        if not layer_ids or len(set(layer_ids)) != len(layer_ids):
            raise CommandError("layer_ids must name at least one layer, each of them once")
        for lid in layer_ids:
            node = root.findLayer(lid)
            if node is None:
                raise CommandError(f"Layer not found in layer tree: {lid}")
            nodes.append(node)
        parent = nodes[0].parent()
        for node in nodes[1:]:
            if node.parent() is not parent:
                raise CommandError("All layers must be in the same group to reorder")

        siblings = list(parent.children())
        slots = sorted(siblings.index(n) for n in nodes)
        new_order = list(siblings)
        for slot, node in zip_strict(slots, nodes):
            new_order[slot] = node
        clones = [n.clone() for n in new_order]
        parent.insertChildNodes(0, clones)
        for node in siblings:
            parent.removeChildNode(node)

        root.setHasCustomLayerOrder(False)
        return {"ok": True, "order": layer_ids}

    def _layer_tree_node(self, node):
        """Recursively build a dict for a layer tree node."""
        if isinstance(node, QgsLayerTreeGroup):
            children = [self._layer_tree_node(c) for c in node.children()]
            result = {
                "type": "group",
                "name": node.name(),
                "visible": node.isVisible(),
                "children": children,
            }
            return result
        elif isinstance(node, QgsLayerTreeLayer):
            layer = node.layer()
            result = {
                "type": "layer",
                "name": node.name(),
                "visible": node.isVisible(),
            }
            if layer:
                result["layer_id"] = layer.id()
                result["layer_type"] = self._get_layer_type(layer)
            return result
        return {"type": "unknown", "name": str(node)}

    @command
    def get_layer_tree(self, **kwargs):
        root = QgsProject.instance().layerTreeRoot()
        children = [self._layer_tree_node(c) for c in root.children()]
        return {"children": children}

    @staticmethod
    def _group(root, name, label):
        """The one group named *name* anywhere under *root*, or raise.

        findGroup() returns the first match, so with two groups of one name
        the layer silently went into whichever the tree listed first.
        """

        def named(node):
            for child in node.children():
                if isinstance(child, QgsLayerTreeGroup):
                    if child.name() == name:
                        yield child
                    yield from named(child)

        matches = list(named(root))
        if not matches:
            raise CommandError(f"{label} not found: {name}")
        if len(matches) > 1:
            raise CommandError(
                f"{len(matches)} groups are named '{name}'; rename one so it can be told apart"
            )
        return matches[0]

    @command
    def create_layer_group(self, name, parent=None, **kwargs):
        root = QgsProject.instance().layerTreeRoot()
        target = self._group(root, parent, "Parent group") if parent else root
        target.addGroup(name)
        return {"name": name, "ok": True}

    @command
    def move_layer_to_group(self, layer_id, group_name, **kwargs):
        project = QgsProject.instance()
        root = project.layerTreeRoot()

        node = root.findLayer(layer_id)
        if node is None:
            raise CommandError(f"Layer not found in tree: {layer_id}")

        target = self._group(root, group_name, "Group")

        clone = node.clone()
        target.addChildNode(clone)
        node.parent().removeChildNode(node)
        return {"ok": True}

    # property name -> (coercion, QgsMapLayer setter). The setter is named
    # rather than bound because the layer only exists per call; the "Supported:"
    # list in the error is now generated from the table, so it cannot go stale.
    _LAYER_PROPERTIES: ClassVar[dict] = {
        "opacity": (_opacity, "setOpacity"),
        "name": (str, "setName"),
        "scale_visibility": (_to_bool, "setScaleBasedVisibility"),
        "min_scale": (float, "setMinimumScale"),
        "max_scale": (float, "setMaximumScale"),
    }

    @command
    def set_layer_property(self, layer_id, property, value, **kwargs):
        layer = self._layer(layer_id)
        coerce, setter = self._pick(self._LAYER_PROPERTIES, property, "property")
        applied = coerce(value)
        getattr(layer, setter)(applied)

        self._refresh_canvas()
        # The coerced value, so the caller sees what was set, not what was sent.
        return {"ok": True, "property": property, "value": applied}

    @command
    def get_layer_extent(self, layer_id, **kwargs):
        layer = self._layer(layer_id)
        result = {**self._extent_dict(layer), "crs": layer.crs().authid()}
        if result["xmin"] is None:
            result["empty"] = True
        return result

    @command
    def get_active_layer(self, **kwargs):
        """Get the currently active (selected) layer in the layer panel."""
        layer = self.iface.activeLayer()
        if not layer:
            return {"active": False, "layer_id": None, "name": None, "type": None}
        return {
            "active": True,
            "layer_id": layer.id(),
            "name": layer.name(),
            "type": self._get_layer_type(layer),
        }

    @command
    def set_active_layer(self, layer_id, **kwargs):
        """Set the active layer by ID."""
        layer = self._layer(layer_id)
        self.iface.setActiveLayer(layer)
        return {"ok": True, "layer_id": layer_id, "name": layer.name()}

    @command
    def get_layer_labeling(self, layer_id, **kwargs):
        """Get labeling configuration for a vector layer."""
        layer = self._get_vector_layer(layer_id)
        result = {
            "layer_id": layer_id,
            "enabled": layer.labelsEnabled(),
        }
        labeling = layer.labeling()
        if labeling:
            settings = labeling.settings()
            result["field_name"] = settings.fieldName
            result["is_expression"] = settings.isExpression
            result["font_size"] = settings.format().size()
            result["color"] = settings.format().color().name()
            result["placement"] = str(settings.placement)
        return result

    @command
    def set_layer_labeling(
        self, layer_id, enabled=True, field_name=None, font_size=None, color=None, **kwargs
    ):
        """Configure labeling for a vector layer."""
        from qgis.core import QgsPalLayerSettings, QgsTextFormat, QgsVectorLayerSimpleLabeling

        layer = self._get_vector_layer(layer_id)

        if not enabled:
            layer.setLabelsEnabled(False)
            layer.triggerRepaint()
            return {"ok": True, "layer_id": layer_id, "enabled": False}

        # Start from the labels the layer has: changing the font size alone used
        # to drop the field, and with it every label.
        labeling = layer.labeling()
        if labeling is not None and labeling.type() == "simple":
            settings = QgsPalLayerSettings(labeling.settings())
        else:
            settings = QgsPalLayerSettings()
        if field_name:
            if layer.fields().indexOf(field_name) < 0:
                raise CommandError(f"Field not found: {field_name}")
            settings.fieldName = field_name
            settings.isExpression = False
        if not settings.fieldName:
            raise CommandError("field_name is required: the layer has no labels to change")

        text_format = QgsTextFormat(settings.format())
        if font_size:
            text_format.setSize(font_size)
        if color:
            text_format.setColor(self._parse_color(color))
        settings.setFormat(text_format)

        labeling = QgsVectorLayerSimpleLabeling(settings)
        layer.setLabeling(labeling)
        layer.setLabelsEnabled(True)
        layer.triggerRepaint()
        return {
            "ok": True,
            "layer_id": layer_id,
            "enabled": True,
            "field_name": settings.fieldName,
        }

    @command
    def get_layer_crs(self, layer_id, **kwargs):
        """Get the CRS of a layer."""
        layer = self._layer(layer_id)
        crs = layer.crs()
        return {
            "layer_id": layer_id,
            "authid": crs.authid(),
            "description": crs.description(),
            "is_geographic": crs.isGeographic(),
            # toProj4() is deprecated in QGIS 4 (toProj() since 3.10); keep the
            # key name, which is what callers read.
            "proj4": crs.toProj() if hasattr(crs, "toProj") else crs.toProj4(),
        }

    @command
    def set_layer_crs(self, layer_id, crs, **kwargs):
        """Set the CRS of a layer."""
        layer = self._layer(layer_id)
        new_crs = QgsCoordinateReferenceSystem(crs)
        if not new_crs.isValid():
            raise CommandError(f"Invalid CRS: {crs}")
        layer.setCrs(new_crs)
        return {"ok": True, "layer_id": layer_id, "crs": new_crs.authid()}

    # service -> (layer class, provider key, default name, uri prefix). The
    # prefix is concatenated rather than str.format()ed: a URL may legitimately
    # contain braces, which format() would try to interpret.
    _WEB_SERVICES: ClassVar[dict] = {
        "xyz": (QgsRasterLayer, "wms", "XYZ Layer", "type=xyz&url="),
        "wms": (QgsRasterLayer, "wms", "WMS Layer", ""),
        "wfs": (QgsVectorLayer, "WFS", "WFS Layer", ""),
    }

    # How a service takes a CRS in its provider uri. A service missing from this
    # table has no say in it: XYZ is a Web Mercator tile scheme and the wms
    # provider ignores `crs=` for `type=xyz` (verified on QGIS 4.0 - the layer
    # comes back EPSG:3857 whatever you ask for), which is exactly why this
    # parameter used to be accepted and then silently dropped.
    _WEB_CRS_URI: ClassVar[dict] = {
        "wms": "crs={crs}&",
        "wfs": "srsname='{crs}' ",
    }
    _WEB_FIXED_CRS = "EPSG:3857"

    def _web_layer_uri(self, service, url, crs, prefix):
        """Build the provider uri, applying *crs* where the service accepts one."""
        if service == "xyz":
            # QGIS splits its uri on "&": "...?x={x}&y={y}&z={z}" lost y and z.
            url = re.sub(rf"&(?!{_XYZ_OPTION})", "%26", url)
        uri = prefix + url
        if not crs:
            return uri
        if not QgsCoordinateReferenceSystem(crs).isValid():
            raise CommandError(f"Invalid CRS: {crs}")
        template = self._WEB_CRS_URI.get(service)
        if template is None:
            # Refuse rather than hand back a layer that is not in the requested
            # CRS: silently ignoring the argument is the bug being fixed here.
            if crs.upper() != self._WEB_FIXED_CRS:
                raise CommandError(
                    f"{service} tile layers are always {self._WEB_FIXED_CRS} (Web Mercator "
                    f"tile scheme), so crs={crs!r} cannot be honoured. Omit crs, or reproject "
                    "the map instead by setting the project CRS."
                )
            return uri
        if f"{template.split('=')[0]}=" in url:
            return uri  # the caller's own uri already specifies it
        return template.format(crs=crs) + uri

    @command
    def add_web_layer(self, url, service, name=None, crs=None, **kwargs):
        """Add a web layer (XYZ, WMS, WFS) to the project.

        *crs* defaults to unset, and only a CRS the caller actually asks for is
        written into the uri. Injecting one by default would override whatever a
        WMS serves natively - which is why the old ``EPSG:3857`` default could
        not have been applied even in principle.
        """
        service = service.lower()
        layer_class, provider, default_name, prefix = self._pick(
            self._WEB_SERVICES, service, "web service"
        )
        uri = self._web_layer_uri(service, url, crs, prefix)
        # A server that wants a password would open the modal credentials dialog.
        with self._quiet_credentials():
            layer = layer_class(uri, name or default_name, provider)

        if not layer.isValid():
            raise CommandError(f"Layer is not valid: {url}{self._load_error(layer)}")

        QgsProject.instance().addMapLayer(layer)
        # Report the CRS the layer actually got, so a caller can see what the
        # service agreed to rather than assuming the requested value stuck.
        return {
            "id": layer.id(),
            "name": layer.name(),
            "type": self._get_layer_type(layer),
            "crs": layer.crs().authid(),
        }

    @command
    def add_table_join(
        self, target_layer_id, join_layer_id, target_field, join_field, prefix="", **kwargs
    ):
        """Add a table join to a vector layer."""
        target_layer = self._get_vector_layer(target_layer_id)
        join_layer = self._get_vector_layer(join_layer_id)
        # addJoin accepts field names neither layer has, and every joined
        # column then reads NULL.
        for lyr, field in ((target_layer, target_field), (join_layer, join_field)):
            if lyr.fields().indexOf(field) < 0:
                raise CommandError(f"Field not found on {lyr.name()}: {field}")

        join_info = QgsVectorLayerJoinInfo()
        join_info.setTargetFieldName(target_field)
        join_info.setJoinLayerId(join_layer.id())
        join_info.setJoinFieldName(join_field)
        join_info.setUsingMemoryCache(True)
        if prefix:
            join_info.setPrefix(prefix)

        if target_layer.addJoin(join_info):
            return {"ok": True}
        else:
            raise CommandError("Failed to add table join")

    @command
    def apply_style_qml(self, layer_id, path=None, qml=None, **kwargs):
        """Apply a QML style (file ``path`` or inline ``qml`` text) to a layer.

        loadNamedStyle reports success on a file it only half understood, so the
        renderer the QML declares is compared with the one the layer ends up
        with; on any failure the previous style is put back.
        """
        if (path is None) == (qml is None):
            raise CommandError("Pass exactly one of 'path' or 'qml'")
        layer = self._layer(layer_id)

        if path is not None:
            # Bytes, so the parser honours the file's own encoding declaration.
            try:
                with open(path, "rb") as f:
                    text = f.read()
            except OSError as e:
                raise CommandError(f"Cannot read QML file {path}: {e.strerror or e}") from e
        else:
            text = qml
        # Qt's parser, the one loadNamedStyle itself reads the QML with: no
        # second XML parser for the same untrusted text.
        doc = QDomDocument()
        ok, error, line, column = doc.setContent(text)
        if not ok:
            raise CommandError(
                f"QML is not well-formed XML: {error} (line {line}, column {column})"
            )
        root = doc.documentElement()
        if root.tagName() != "qgis":
            raise CommandError(f"QML root element must be <qgis>, got <{root.tagName()}>")

        vector = root.firstChildElement("renderer-v2")
        raster = root.firstChildElement("pipe").firstChildElement("rasterrenderer")
        own, other = (raster, vector) if layer.type() == LAYER_RASTER else (vector, raster)
        if own.isNull() and not other.isNull():
            kind = "vector" if own is raster else "raster"
            raise CommandError(f"QML holds a {kind} style; layer {layer.name()} is not {kind}")
        declared = None if own.isNull() else own.attribute("type") or None

        previous = QgsMapLayerStyle()
        previous.readFromLayer(layer)
        if path is not None:
            message, success = layer.loadNamedStyle(path)
        else:
            fd, tmp = tempfile.mkstemp(suffix=".qml")
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    f.write(qml)
                message, success = layer.loadNamedStyle(tmp)
            finally:
                os.remove(tmp)

        # Mesh and annotation layers have no renderer() at all.
        renderer = layer.renderer() if hasattr(layer, "renderer") else None
        loaded = renderer.type() if renderer is not None else None
        if not success or (declared and loaded != declared):
            previous.writeToLayer(layer)
            if success:
                message = f"QML declares renderer '{declared}' but QGIS loaded '{loaded}'"
            raise CommandError(f"Failed to apply style, previous style restored: {message}")

        layer.triggerRepaint()
        self._refresh_symbology(layer.id())
        return {"ok": True, "renderer": loaded, "message": message}

    @command
    def save_style_qml(self, layer_id, path, **kwargs):
        """Save a layer's style to a QML file."""
        layer = self._layer(layer_id)

        message, success = layer.saveNamedStyle(path)
        if success:
            return {"ok": True, "path": path}
        else:
            raise CommandError(f"Failed to save style: {message}")

    @command
    def export_layer(
        self, layer_id, output_path, target_crs=None, filter_expression=None, **kwargs
    ):
        """Export a vector/raster layer to disk. target_crs reprojects; format by extension."""
        layer = self._require_available(self._layer(layer_id))
        self._check_output_file(output_path, layer)
        if target_crs:
            self._parse_crs(target_crs)  # an invalid one wrote a file without a CRS

        if layer.type() == LAYER_VECTOR:
            src = layer
            # Only the first run reads the layer, so only it can skip invalid features.
            warnings = None
            if filter_expression:
                self._check_filter_expression(layer, filter_expression)
                r, warnings = self._run_alg_with_warnings(
                    "native:extractbyexpression",
                    {"INPUT": layer, "EXPRESSION": filter_expression, "OUTPUT": "memory:"},
                )
                src = r["OUTPUT"]
            if target_crs:
                _, saved = self._run_alg_with_warnings(
                    "native:reprojectlayer",
                    {"INPUT": src, "TARGET_CRS": target_crs, "OUTPUT": output_path},
                )
            else:
                _, saved = self._run_alg_with_warnings(
                    "native:savefeatures", {"INPUT": src, "OUTPUT": output_path}
                )
            return {"ok": True, "output": output_path, **(saved if warnings is None else warnings)}

        if layer.type() == LAYER_RASTER:
            if filter_expression:
                # Ignoring it would hand back the whole raster as if filtered.
                raise CommandError("filter_expression applies to vector layers only")
            if not target_crs:
                self._run_alg("gdal:translate", {"INPUT": layer, "OUTPUT": output_path})
                return {"ok": True, "output": output_path}
            params = {"INPUT": layer, "TARGET_CRS": target_crs, "OUTPUT": output_path}
            dp = layer.dataProvider()
            # gdalwarp carries a source nodata over to the fill; without one it
            # fills the cells outside the reprojected footprint with 0, which
            # reads as real data. An alpha band marks them instead; gdalwarp
            # carries a source alpha band over by itself, but only the last one.
            bands = range(1, layer.bandCount() + 1)
            alpha = dp.colorInterpretation(layer.bandCount()) != RASTER_ALPHA_BAND and not all(
                dp.sourceHasNoDataValue(band) for band in bands
            )
            if alpha:
                params["EXTRA"] = "-dstalpha"
            self._run_alg("gdal:warpreproject", params)
            result = {"ok": True, "output": output_path}
            if alpha:
                result["alpha_band_added"] = True
                result["note"] = (
                    "The source has no nodata value, so an alpha band (the last band) marks "
                    "the cells outside the reprojected footprint; they would otherwise read as 0."
                )
            return result

        raise CommandError(f"Unsupported layer type for export: {layer_id}")
