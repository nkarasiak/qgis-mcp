"""The configurator's writes to the user's own MCP client configs (match install.py's)."""

import json
import os
import stat
import sys

import pytest


@pytest.fixture
def configurator(plugin_handlers):
    import qgis_mcp_plugin.configurator as mod

    return mod


def test_a_new_config_is_written(configurator, tmp_path):
    path = tmp_path / "mcp.json"
    configurator.write_json_atomic(path, {"mcpServers": {"qgis": {}}})
    assert json.loads(path.read_text()) == {"mcpServers": {"qgis": {}}}
    assert not (tmp_path / "mcp.json.qgis-mcp.bak").exists(), "nothing to back up"
    assert sorted(p.name for p in tmp_path.iterdir()) == ["mcp.json"]


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX modes")
def test_a_private_config_stays_private(configurator, tmp_path):
    path = tmp_path / "mcp.json"
    path.write_text('{"env": {"API_KEY": "k"}}')
    path.chmod(0o600)
    configurator.write_json_atomic(path, {"env": {"API_KEY": "k"}, "mcpServers": {}})
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX modes")
def test_the_temp_file_is_private_while_it_holds_the_config(configurator, tmp_path, monkeypatch):
    """It got the umask's 0644 until copymode ran, readable by others with the keys in it."""
    path = tmp_path / "mcp.json"
    path.write_text("{}")
    path.chmod(0o600)
    stale = tmp_path / "mcp.json.tmp"
    stale.write_text("left over")
    stale.chmod(0o644)
    modes = []
    real_dump = configurator.json.dump

    def dump(data, f, **kwargs):
        modes.append(stat.S_IMODE(os.fstat(f.fileno()).st_mode))
        return real_dump(data, f, **kwargs)

    monkeypatch.setattr(configurator.json, "dump", dump)
    configurator.write_json_atomic(path, {"env": {"API_KEY": "k"}})
    assert modes == [0o600]
    assert json.loads(path.read_text()) == {"env": {"API_KEY": "k"}}
    # install.py's staging file at the old fixed name is not touched.
    assert stale.read_text() == "left over"


@pytest.mark.skipif(sys.platform == "win32", reason="symlinks need privileges")
def test_a_symlinked_config_is_written_through(configurator, tmp_path):
    real = tmp_path / "dotfiles" / "mcp.json"
    real.parent.mkdir()
    real.write_text("{}")
    link = tmp_path / "mcp.json"
    link.symlink_to(real)

    configurator.write_json_atomic(link, {"mcpServers": {"qgis": {}}})

    assert link.is_symlink(), "the dotfile manager's link must survive"
    assert json.loads(real.read_text()) == {"mcpServers": {"qgis": {}}}


def test_the_original_is_kept_once_and_never_overwritten(configurator, tmp_path):
    path = tmp_path / "mcp.json"
    path.write_text('{"original": true}')
    configurator.write_json_atomic(path, {"first": 1})
    configurator.write_json_atomic(path, {"second": 2})
    backup = tmp_path / "mcp.json.qgis-mcp.bak"
    assert json.loads(backup.read_text()) == {"original": True}
    assert json.loads(path.read_text()) == {"second": 2}


def test_a_failed_write_leaves_the_config_and_no_temp_file(configurator, tmp_path):
    path = tmp_path / "mcp.json"
    path.write_text('{"keep": true}')
    with pytest.raises(TypeError):
        configurator.write_json_atomic(path, {"bad": object()})
    assert json.loads(path.read_text()) == {"keep": True}
    assert sorted(p.name for p in tmp_path.iterdir()) == ["mcp.json"], "temp file left behind"


def test_a_config_with_a_bom_is_read(configurator, tmp_path):
    path = tmp_path / "mcp.json"
    path.write_bytes(b'\xef\xbb\xbf{"mcpServers": {}}')
    assert configurator.read_json_config(path) == {"mcpServers": {}}
