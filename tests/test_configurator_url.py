"""The server archive Apply Config writes (#63, "Apply Config points at main").

By default the configurator pins the MCP server to the release tag of the
plugin it runs in, so Apply never moves an install onto a moving branch and the
two halves match. "Always pull latest" still follows main.
"""

import ast
from pathlib import Path

import pytest

CONFIGURATOR = Path(__file__).resolve().parents[1] / "qgis_mcp_plugin" / "configurator.py"
MAIN = "https://github.com/nkarasiak/qgis-mcp/archive/refs/heads/main.zip"


@pytest.fixture
def constants(plugin_handlers):
    import qgis_mcp_plugin.constants as mod

    return mod


def test_a_release_is_pinned_to_its_tag(constants):
    assert constants.server_archive_url("0.15.5") == (
        "https://github.com/nkarasiak/qgis-mcp/archive/refs/tags/v0.15.5.zip"
    )


def test_latest_follows_main(constants):
    assert constants.server_archive_url("0.15.5", latest=True) == MAIN


@pytest.mark.parametrize("version", ["unknown", "", "0.16.0-dev", "0.16.0.dev1+g1234", "1", None])
def test_a_version_with_no_tag_falls_back_to_main(constants, version):
    assert constants.server_archive_url(version) == MAIN


def test_the_tag_matches_the_release_tags(constants):
    """Tags are v<version>, as in the release workflow (v0.15.5 for 0.15.5)."""
    url = constants.server_archive_url(constants.plugin_version())
    if url != MAIN:
        assert url.endswith(f"/tags/v{constants.plugin_version()}.zip")


def test_the_configurator_hardcodes_no_archive_url():
    """Every uvx line (config entry, CLI command, Hermes .bat) goes through _server_url."""
    source = CONFIGURATOR.read_text(encoding="utf-8")
    strings = [
        node.value
        for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.Constant) and isinstance(node.value, str)
    ]
    assert not [s for s in strings if "archive/refs" in s]
    # The dialog cannot be built without Qt, so the wiring is checked in the source:
    assert "return server_archive_url(plugin_version(), latest=refresh)" in source
    assert source.count("self._server_url(refresh)") == 4  # entry, CLI preview, Hermes, Vibe
