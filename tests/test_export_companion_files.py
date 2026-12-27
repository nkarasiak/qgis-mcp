"""A new .shp or .gpkg must not take over files that are already there."""

import pytest


@pytest.fixture
def check(plugin_handlers):
    from qgis_mcp_plugin.handlers.base import HandlerBase

    return HandlerBase._check_output_file


@pytest.mark.parametrize(
    "output, existing",
    [
        ("t.shp", "t.dbf"),
        ("t.shp", "t.shx"),
        ("t.shp", "t.prj"),
        ("t.shp", "t.cpg"),
        ("t.shp", "t.qix"),
        ("t.gpkg", "t.gpkg-journal"),
        ("t.gpkg", "t.gpkg-wal"),
    ],
)
def test_a_new_output_is_refused_over_a_companion_file(check, tmp_path, output, existing):
    from qgis_mcp_plugin.errors import CommandError

    (tmp_path / existing).write_text("someone's data")
    with pytest.raises(CommandError, match=existing):
        check(str(tmp_path / output))


def test_unrelated_files_do_not_block_an_export(check, tmp_path):
    for name in ("t.csv", "t.qml", "other.dbf", "t.gpkg-wal"):
        (tmp_path / name).write_text("x")
    check(str(tmp_path / "t.shp"))
    check(str(tmp_path / "t.geojson"))


def test_an_existing_shapefile_is_still_overwritten(check, tmp_path, monkeypatch):
    from qgis_mcp_plugin.handlers.base import HandlerBase

    monkeypatch.setattr(HandlerBase, "_sublayer_names", staticmethod(lambda path: ["t"]))
    for name in ("t.shp", "t.dbf", "t.shx"):
        (tmp_path / name).write_text("x")
    check(str(tmp_path / "t.shp"))
