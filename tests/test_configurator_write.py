"""The configurator's writes to the user's own MCP client configs (match install.py's)."""

import json
import os
import stat
import sys
from pathlib import Path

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
    real_copymode = configurator.shutil.copymode

    def copymode(src, dst):
        assert "API_KEY" in Path(dst).read_text()
        modes.append(stat.S_IMODE(os.stat(dst).st_mode))
        real_copymode(src, dst)

    monkeypatch.setattr(configurator.shutil, "copymode", copymode)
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


NEW = {"command": "uvx", "args": ["--from", "new.zip", "qgis-mcp-server"]}


def test_apply_keeps_the_users_env_and_other_settings(configurator):
    """The token and restricted mode live in env: losing them on Apply unlocked or broke it."""
    old = {
        "command": "uvx",
        "args": ["--from", "old.zip", "qgis-mcp-server"],
        "env": {"QGIS_MCP_TOKEN": "s", "QGIS_MCP_MODE": "restricted"},
        "disabled": False,
    }
    merged = configurator.merged_entry(old, NEW)
    assert merged == {**NEW, "env": old["env"], "disabled": False}
    assert "QGIS_MCP_PORT" not in old["env"], "the old entry is not modified"


def test_a_url_entry_keeps_only_its_env(configurator):
    old = {"type": "http", "url": "http://x", "headers": {}, "env": {"A": "1"}}
    assert configurator.merged_entry(old, NEW) == {**NEW, "env": {"A": "1"}}


@pytest.mark.parametrize("old", [None, "text", [1], {}])
def test_an_unusable_old_entry_is_replaced(configurator, old):
    assert configurator.merged_entry(old, NEW) == NEW


@pytest.mark.parametrize(
    ("env", "port", "expected"),
    [
        ({}, 9876, None),
        ({}, 9877, "9877"),
        ({"QGIS_MCP_PORT": "9877"}, 9876, "9876"),
        ({"QGIS_MCP_HOST": "10.0.0.2"}, 9877, None),
        ({"QGIS_MCP_INSTANCES": "a=9876,b=9877"}, 9877, None),
    ],
)
def test_the_entry_follows_this_qgis_port(configurator, env, port, expected):
    merged = configurator.merged_entry({"command": "uvx", "env": env}, NEW, port)
    assert merged.get("env", {}).get("QGIS_MCP_PORT") == expected


def test_opencode_keeps_its_environment_key(configurator):
    old = {"type": "local", "command": ["uvx"], "environment": {"QGIS_MCP_TOKEN": "s"}}
    new = {"type": "local", "command": ["uvx", "new"]}
    merged = configurator.merged_entry(old, new, 9877, "environment")
    assert merged["environment"] == {"QGIS_MCP_TOKEN": "s", "QGIS_MCP_PORT": "9877"}
    assert "env" not in merged


def test_a_config_with_comments_is_read_but_flagged(configurator, tmp_path):
    path = tmp_path / "settings.json"
    path.write_text('// Zed\n{"url": "https://x/, }", /* a */ "context_servers": {"a": 1,},}\n')
    data, plain = configurator.load_config(path)
    assert data == {"url": "https://x/, }", "context_servers": {"a": 1}}
    assert plain is False


@pytest.mark.parametrize("text", ["", " \n"])
def test_an_empty_file_is_an_empty_config(configurator, tmp_path, text):
    path = tmp_path / "mcp.json"
    path.write_text(text)
    assert configurator.load_config(path) == ({}, True)


@pytest.mark.parametrize("text", ["[1]", '"a"', "{broken"])
def test_an_unusable_config_is_refused(configurator, tmp_path, text):
    path = tmp_path / "mcp.json"
    path.write_text(text)
    with pytest.raises(ValueError, match="JSON"):
        configurator.load_config(path)


def test_a_section_is_a_dict_or_refused(configurator):
    assert configurator.config_section({}, "mcp") == {}
    assert configurator.config_section({"mcp": None}, "mcp") == {}
    with pytest.raises(ValueError, match="mcp"):
        configurator.config_section({"mcp": []}, "mcp")


def test_the_pinned_release_is_found_in_either_shape(configurator):
    url = "https://github.com/nkarasiak/qgis-mcp/archive/refs/tags/v0.16.2.zip"
    assert configurator.pinned_release({"command": "uvx", "args": ["--from", url]}) == "0.16.2"
    assert configurator.pinned_release({"command": ["uvx", "--from", url]}) == "0.16.2"
    assert configurator.pinned_release({"command": "uvx", "args": None}) is None
    assert configurator.pinned_release(None) is None


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX modes")
@pytest.mark.parametrize("hard_links", [True, False])
def test_the_backup_is_private_and_whole_under_its_name(
    configurator, tmp_path, monkeypatch, hard_links
):
    path = tmp_path / "mcp.json"
    path.write_text('{"API_KEY": "k"}')
    path.chmod(0o600)
    modes = []
    real_copy2 = configurator.shutil.copy2

    def copy2(src, dst):
        assert not str(dst).endswith(".bak"), "a copy cut short would pass for the backup"
        modes.append(stat.S_IMODE(os.stat(dst).st_mode))
        return real_copy2(src, dst)

    def no_link(src, dst):
        raise OSError("not supported")

    if not hard_links:
        monkeypatch.setattr(configurator.os, "link", no_link)

    monkeypatch.setattr(configurator.shutil, "copy2", copy2)
    configurator.write_json_atomic(path, {})

    assert modes == [0o600]
    assert (tmp_path / "mcp.json.qgis-mcp.bak").read_text() == '{"API_KEY": "k"}'
    assert sorted(p.name for p in tmp_path.iterdir()) == ["mcp.json", "mcp.json.qgis-mcp.bak"]


@pytest.mark.parametrize("hard_links", [True, False])
@pytest.mark.parametrize("raced", [True, False])
def test_the_first_backup_stays(configurator, tmp_path, monkeypatch, hard_links, raced):
    """Another program made its own backup and write just after we saw there was none."""
    path = tmp_path / "mcp.json"
    backup = tmp_path / "mcp.json.qgis-mcp.bak"
    path.write_text('{"a": "original"}')
    real_copy2 = configurator.shutil.copy2

    def copy2(src, dst):
        if raced and not backup.exists():
            backup.write_text('{"a": "original"}')
            path.write_text('{"a": "theirs"}')
        return real_copy2(src, dst)

    def no_link(src, dst):
        raise OSError("not supported")

    monkeypatch.setattr(configurator.shutil, "copy2", copy2)
    if not hard_links:
        monkeypatch.setattr(configurator.os, "link", no_link)
    configurator.write_json_atomic(path, {"a": "ours"})

    assert json.loads(backup.read_text()) == {"a": "original"}
    assert json.loads(path.read_text()) == {"a": "ours"}
    assert len(list(tmp_path.iterdir())) == 2


def test_only_our_own_refresh_flag_is_removed(configurator):
    args = ["--refresh-package", "other", "--from", "x.zip", "qgis-mcp-server"]
    assert not configurator._qgis_entry_has_refresh({"command": "uvx", "args": args})

    entry = {"command": "uvx", "args": ["--refresh-package", "qgis-mcp", *args]}
    assert configurator._qgis_entry_has_refresh(entry)
    assert configurator._remove_refresh_from_entry(entry)["args"] == args


def test_a_refresh_check_survives_an_entry_without_args(configurator):
    assert not configurator._qgis_entry_has_refresh({"command": "uvx", "args": None})


@pytest.mark.parametrize(
    ("entry", "problem"),
    [
        (None, "Not configured"),
        ("uvx", "no command"),
        (["uvx"], "no command"),
        ({"args": []}, "no command"),
        ({"command": "uvx", "env": True}, "not a JSON object"),
        ({"command": "uvx", "env": []}, "not a JSON object"),
        ({"command": "uvx", "env": None}, None),
        ({"command": ["uvx"], "env": {"A": "b"}}, None),
        ({"url": "http://localhost:8000/mcp"}, None),
        # Not told to click Apply Config, which would drop the url.
        ({"url": "http://localhost:8000/mcp", "env": []}, None),
        ({"serverUrl": "http://localhost:8000/mcp"}, None),
    ],
)
def test_an_entry_no_client_can_launch_is_not_called_configured(configurator, entry, problem):
    found = configurator.entry_problem(entry)

    assert (found is None) if problem is None else (problem in found)


def test_apply_repairs_an_env_that_is_not_an_object(configurator):
    merged = configurator.merged_entry({"command": "x", "env": True}, {"command": "uvx"})

    assert merged == {"command": "uvx"}


@pytest.mark.parametrize("port", [9876, 9999])
def test_the_vibe_preview_matches_the_installer(configurator, port):
    import install

    command, args = "/opt/My Tools/uv", ["--directory", "/tmp/a b", "run"]
    line, block = configurator.vibe_preview_text(command, args, port).split("\n\n")
    if port == 9876:
        assert line == install._vibe_command_text(command, args)
        assert block == install._vibe_toml_block(command, args)
    else:
        assert "--env QGIS_MCP_PORT=9999" in line
        assert block == install._vibe_toml_block(command, args) + (
            '\nenv = { QGIS_MCP_PORT = "9999" }'
        )
