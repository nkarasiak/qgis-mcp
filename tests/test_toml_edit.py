"""Codex's config.toml: only the qgis entry changes, or nothing is written (#102)."""

import sys

import pytest

tomllib = pytest.importorskip("tomllib", reason="needs Python 3.11")

NEW = {"command": "uvx", "args": ["--from", "new.zip", "qgis-mcp-server"]}
CODEX = """\
# my settings
model = "x"  # keep

[mcp_servers.other]
command = "foo"

[mcp_servers.qgis]
command = "old"
args = [
  "--from",  # a comment, and a ]
  "old.zip",
]
startup_timeout_sec = 40

[mcp_servers.qgis.env]
# the token
QGIS_MCP_TOKEN = "s"

[projects."/home/me"]
trust_level = "trusted"
"""


@pytest.fixture
def toml_edit(plugin_handlers):
    import qgis_mcp_plugin.toml_edit as mod

    return mod


@pytest.fixture
def configurator(plugin_handlers):
    import qgis_mcp_plugin.configurator as mod

    return mod


def test_an_entry_is_updated_in_place(toml_edit):
    env = {"QGIS_MCP_TOKEN": "s", "QGIS_MCP_PORT": "9877"}
    entry = {**NEW, "startup_timeout_sec": 40, "env": env}

    text = toml_edit.with_entry(CODEX, "mcp_servers", "qgis", entry)

    data = tomllib.loads(text)
    assert data["mcp_servers"]["qgis"] == entry
    before = CODEX.splitlines()
    gone = [line for line in before if line not in text.splitlines()]
    assert gone == [
        'command = "old"',
        "args = [",
        '  "--from",  # a comment, and a ]',
        '  "old.zip",',
        "]",
    ]


@pytest.mark.parametrize("text", ["", 'model = "x"', 'model = "x"\n\n\n', "# only\r\na = 1\r\n"])
def test_a_first_entry_is_added_at_the_end(toml_edit, text):
    entry = {**NEW, "env": {"QGIS_MCP_PORT": "9877"}}

    result = toml_edit.with_entry(text, "mcp_servers", "qgis", entry)

    assert result.startswith(text)
    assert result.endswith("\n")
    assert ("\r\n" in result) is ("\r\n" in text)
    assert tomllib.loads(result) == {
        **tomllib.loads(text),
        "mcp_servers": {"qgis": entry},
    }


@pytest.mark.parametrize(
    "old",
    [
        '[mcp_servers.qgis]\ncommand = "a"\nenv = { A = "1" }\n',
        '[mcp_servers.qgis]\ncommand = "a"\n[mcp_servers.qgis.env]\nA = "1"\n',
        "[ mcp_servers . \"qgis\" ] # c\n'command' = 'a'\nenv.A = \"1\"\n",
        '[mcp_servers.qgis]\r\ncommand = "a"\r\nenv = { A = "1" }\r\n[z]\r\nk = 1\r\n',
    ],
)
def test_the_users_env_is_kept_however_it_is_written(configurator, tmp_path, old):
    path = tmp_path / "config.toml"
    path.write_bytes(old.encode())
    data, plain = configurator.load_config(path)
    entry = configurator.merged_entry(data["mcp_servers"]["qgis"], NEW)

    configurator.save_entry(path, data, "mcp_servers", entry)

    text = path.read_bytes().decode()
    assert plain
    assert tomllib.loads(text)["mcp_servers"]["qgis"] == {**NEW, "env": {"A": "1"}}
    assert text.count("\r\n") == (text.count("\n") if "\r\n" in old else 0)


def test_dotted_env_keys_take_the_port_too(toml_edit):
    text = '[mcp_servers.qgis]\ncommand = "a"\nenv.A = "1"\nenv."B" = "2"\n# end\n'
    entry = {**NEW, "env": {"A": "1", "B": "2", "QGIS_MCP_PORT": "9877"}}

    result = toml_edit.with_entry(text, "mcp_servers", "qgis", entry)

    assert tomllib.loads(result)["mcp_servers"]["qgis"] == entry
    assert result.endswith("# end\n")


@pytest.mark.parametrize("quotes", ['"""', "'''"])
def test_a_text_that_looks_like_a_table_is_left_alone(toml_edit, quotes):
    fake = f"note = {quotes}\n[mcp_servers.qgis]\ncommand = 1\n{quotes}\n"
    text = f'{fake}[mcp_servers.qgis]\ncommand = "a"\n{fake}args = [\n["x"],\n]\n[z]\n'
    old = tomllib.loads(text)["mcp_servers"]["qgis"]

    result = toml_edit.with_entry(text, "mcp_servers", "qgis", {**old, **NEW})

    assert tomllib.loads(result)["mcp_servers"]["qgis"] == {**old, **NEW}
    assert result.count(fake) == 2


@pytest.mark.parametrize("entry", ['[mcp_servers.qgis]\r\ncommand = "a"\r\n', ""])
def test_other_lines_keep_their_own_line_ends(toml_edit, entry):
    text = f"# unix\na = 1\n{entry}[z]\r\nb = 2\nc = 3"

    result = toml_edit.with_entry(text, "mcp_servers", "qgis", dict(NEW))

    assert result.startswith("# unix\na = 1\n")
    assert "[z]\r\nb = 2\nc = 3" in result
    assert 'command = "uvx"\r\n' in result


@pytest.mark.parametrize("text", ["[z]\r\nb = 2\n", "a = 1\nb = 2\r\n", "[z]\r\nb = 2\n\r\n\n"])
def test_an_added_entry_changes_no_line_end(toml_edit, text):
    result = toml_edit.with_entry(text, "mcp_servers", "qgis", dict(NEW))

    assert result.startswith(text)
    assert tomllib.loads(result)["mcp_servers"]["qgis"] == NEW


def test_a_file_changed_since_it_was_read_is_not_overwritten(configurator, tmp_path):
    path = tmp_path / "config.toml"
    path.write_text('[mcp_servers.qgis]\ncommand = "a"\n')
    data, _ = configurator.load_config(path)
    path.write_text(CODEX)

    with pytest.raises(ValueError, match="just been changed"):
        configurator.save_entry(path, data, "mcp_servers", dict(NEW))

    assert path.read_text() == CODEX


def test_a_setting_can_be_taken_out_again(toml_edit):
    text = '[mcp_servers.qgis]\nurl = "http://x"\nenv = { A = "1", B = "2" }\n'

    result = toml_edit.with_entry(text, "mcp_servers", "qgis", {**NEW, "env": {"A": "1"}})

    assert tomllib.loads(result)["mcp_servers"]["qgis"] == {**NEW, "env": {"A": "1"}}


@pytest.mark.parametrize(
    "text",
    [
        'mcp_servers = { qgis = { command = "a" } }\n',
        '[mcp_servers]\nqgis = { command = "a" }\n',
        'mcp_servers = { other = { command = "a" } }\n',
    ],
)
def test_a_form_that_cannot_be_edited_is_refused_and_not_written(configurator, tmp_path, text):
    path = tmp_path / "config.toml"
    path.write_text(text)
    data, _ = configurator.load_config(path)

    with pytest.raises(ValueError, match="cannot be changed safely"):
        configurator.save_entry(path, data, "mcp_servers", dict(NEW))

    assert path.read_text() == text
    assert [p.name for p in tmp_path.iterdir()] == ["config.toml"]


def test_odd_strings_survive(toml_edit):
    entry = {"command": 'C:\\Program Files\\uv "x".exe', "args": ["é", "日本", "a\tb", "😀"]}

    text = toml_edit.with_entry("", "mcp_servers", "qgis", entry)

    assert tomllib.loads(text)["mcp_servers"]["qgis"] == entry


@pytest.mark.parametrize("body", ["", 'A = "1"\n'])
def test_a_table_the_entry_loses_goes_but_comments_stay(toml_edit, body):
    text = f'[mcp_servers.qgis]\nurl = "x"\n[mcp_servers.qgis.env]\n{body}\n# about z\n[z]\n'

    result = toml_edit.with_entry(text, "mcp_servers", "qgis", dict(NEW))

    assert tomllib.loads(result) == {"mcp_servers": {"qgis": NEW}, "z": {}}
    assert result.endswith("\n# about z\n[z]\n")


def test_a_broken_file_is_refused(configurator, tmp_path):
    path = tmp_path / "config.toml"
    path.write_text("a = [")
    with pytest.raises(ValueError, match="not valid TOML"):
        configurator.load_config(path)


def test_the_original_is_kept_aside_and_stays_private(configurator, tmp_path):
    path = tmp_path / "config.toml"
    path.write_text(CODEX)
    path.chmod(0o600)
    data, _ = configurator.load_config(path)
    entry = configurator.merged_entry(data["mcp_servers"]["qgis"], NEW)

    configurator.save_entry(path, data, "mcp_servers", entry)

    assert (tmp_path / "config.toml.qgis-mcp.bak").read_text() == CODEX
    if sys.platform != "win32":
        assert path.stat().st_mode & 0o777 == 0o600


def test_codex_is_a_file_client_only_where_toml_can_be_read(configurator, tmp_path, monkeypatch):
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    codex = configurator._client_config_registry(tmp_path)["codex"]
    assert codex == {"path": tmp_path / "config.toml", "key": "mcp_servers"}

    monkeypatch.setattr(configurator.toml_edit, "tomllib", None)
    assert configurator._client_config_registry(tmp_path)["codex"]["print_only"]
