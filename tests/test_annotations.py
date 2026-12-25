"""Every tool tells the client what it does: read, only add, or possibly destroy.

A client takes a tool with no ``destructiveHint`` as destructive, and one with
``destructiveHint=False`` as safe to run without asking. So both have to be said.
"""

import os
import sys
from unittest.mock import AsyncMock

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

import qgis_mcp.server as srv
from qgis_mcp.compound_tools import FastMCP, register_compound_tools

# These only add something or change the view. A tool that can replace a value or a
# file, delete, or run a caller's SQL, code or algorithm does not belong here.
ADDITIVE_TOOLS = {
    "add_bookmark",
    "add_field",
    "add_layout_label",
    "add_layout_legend",
    "add_layout_map",
    "add_layout_picture",
    "add_layout_scalebar",
    "add_layout_table",
    "add_raster_layer",
    "add_table_join",
    "add_vector_layer",
    "add_web_layer",
    "apply_map_theme",
    "clear_selection",
    "create_cartography_layout",
    "create_checkpoint",
    "create_layer_group",
    "create_layout",
    "create_memory_layer",
    "create_postgresql_connection",
    "create_processing_model",
    "duplicate_layer",
    "move_layer_to_group",
    "select_features",
    "set_active_layer",
    "set_canvas_extent",
    "set_canvas_scale",
    "set_layer_order",
    "set_layer_visibility",
    "start_editing",
    "zoom_to_layer",
}
ADDITIVE_COMPOUND_TOOLS = {"active_layer", "canvas", "layer_tree", "selection"}


def _hint(tool, camel, snake):
    """A hint on mcp 1.x (camelCase) or 2.x (snake_case)."""
    annotations = tool.annotations
    return getattr(annotations, camel if hasattr(annotations, camel) else snake, None)


def _additive(tools):
    """The tools marked additive, after checking that each one says what it is."""
    unclear, additive = [], set()
    for tool in tools:
        read_only = _hint(tool, "readOnlyHint", "read_only_hint")
        destructive = _hint(tool, "destructiveHint", "destructive_hint")
        if not read_only and destructive is None:
            unclear.append(tool.name)
        elif not read_only and not destructive:
            additive.add(tool.name)
    assert unclear == [], "these need readOnlyHint=True or an explicit destructiveHint"
    return additive


@pytest.mark.asyncio
async def test_every_tool_is_annotated_and_only_the_listed_ones_are_additive():
    assert _additive(await srv.mcp.list_tools()) == ADDITIVE_TOOLS


@pytest.mark.asyncio
async def test_every_compound_tool_is_annotated_and_only_the_listed_ones_are_additive():
    mcp = FastMCP("compound-annotations")
    register_compound_tools(mcp, _send=AsyncMock(), _confirm_destructive=AsyncMock())
    assert _additive(await mcp.list_tools()) == ADDITIVE_COMPOUND_TOOLS
