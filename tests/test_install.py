"""Unit tests for install.py: JSONC stripping, atomic config writes, config merge."""

import argparse
import ast
import json
import os
import shlex
import stat
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import install


def test_jsonc_keeps_comment_markers_inside_strings():
    text = '{"glob": "/*.log", "b": "x*/y", "url": "https://x/y", "ok": 1}'
    assert json.loads(install._jsonc_to_json(text)) == {
        "glob": "/*.log",
        "b": "x*/y",
        "url": "https://x/y",
        "ok": 1,
    }


def test_jsonc_strips_comments_and_trailing_commas():
    text = """{
        // line comment
        "a": 1, /* block
        spanning lines */
        "b": [1, 2,],
    }"""
    assert json.loads(install._jsonc_to_json(text)) == {"a": 1, "b": [1, 2]}


def test_write_json_is_atomic(tmp_path):
    path = tmp_path / "mcp.json"
    path.write_text('{"old": true}\n', encoding="utf-8")

    install._write_json(path, {"new": True})

    assert json.loads(path.read_text(encoding="utf-8")) == {"new": True}
    assert list(tmp_path.iterdir()) == [path], "temp file left behind"


def test_write_json_leaves_original_when_serialization_fails(tmp_path):
    path = tmp_path / "mcp.json"
    path.write_text('{"old": true}\n', encoding="utf-8")

    try:
        install._write_json(path, {"bad": object()})
    except TypeError:
        pass
    else:
        raise AssertionError("expected TypeError on unserializable value")

    assert json.loads(path.read_text(encoding="utf-8")) == {"old": True}
    assert list(tmp_path.iterdir()) == [path], "temp file left behind"


def test_write_json_stages_under_a_name_of_its_own(tmp_path, monkeypatch):
    """The QGIS configurator writes the same configs: one fixed staging name let
    each writer remove or rename into place the other's half-written file."""
    path = tmp_path / "mcp.json"
    staged = []
    real_replace = install.os.replace

    def replace(src, dst):
        staged.append(Path(src).name)
        return real_replace(src, dst)

    monkeypatch.setattr(install.os, "replace", replace)
    install._write_json(path, {"a": 1})
    install._write_json(path, {"b": 2})
    assert len(set(staged)) == 2 and "mcp.json.tmp" not in staged
    assert json.loads(path.read_text(encoding="utf-8")) == {"b": 2}


def test_configure_client_merges_into_existing_config(tmp_path, monkeypatch):
    path = tmp_path / "cursor.json"
    path.write_text(
        json.dumps({"other": 1, "mcpServers": {"keepme": {"command": "x"}}}), encoding="utf-8"
    )
    monkeypatch.setattr(
        install, "_client_registry", lambda: {"cursor": {"path": path, "key": "mcpServers"}}
    )

    install.configure_client("cursor", remote=True)

    config = json.loads(path.read_text(encoding="utf-8"))
    assert config["other"] == 1
    assert config["mcpServers"]["keepme"] == {"command": "x"}
    assert config["mcpServers"]["qgis"] == install._remote_entry()
    assert list(tmp_path.glob("cursor.json.bak-*")), "no backup written"


def test_configure_client_keeps_the_entrys_env(tmp_path, monkeypatch):
    """env can hold QGIS_MCP_TOKEN: a second install run must not drop it."""
    path = tmp_path / "mcp.json"
    old = {"command": "old", "args": [], "env": {"QGIS_MCP_TOKEN": "s"}}
    path.write_text(json.dumps({"mcpServers": {"qgis": old}}))
    monkeypatch.setattr(
        install, "_client_registry", lambda: {"cursor": {"path": path, "key": "mcpServers"}}
    )
    install.configure_client("cursor", remote=True)
    entry = json.loads(path.read_text())["mcpServers"]["qgis"]
    assert entry == {**install._remote_entry(), "env": {"QGIS_MCP_TOKEN": "s"}}


def test_opencode_config_is_under_the_home_on_windows_too(monkeypatch):
    """opencode reads ~/.config/opencode on every platform, never %APPDATA%."""
    monkeypatch.setattr(install.sys, "platform", "win32")
    path = install._client_registry()["opencode"]["path"]
    assert path == install._home() / ".config" / "opencode" / "config.json"


def test_unconfigure_client_drops_empty_key(tmp_path, monkeypatch):
    path = tmp_path / "cursor.json"
    path.write_text(json.dumps({"mcpServers": {"qgis": {"command": "uvx"}}}), encoding="utf-8")
    monkeypatch.setattr(
        install, "_client_registry", lambda: {"cursor": {"path": path, "key": "mcpServers"}}
    )

    install.unconfigure_client("cursor")

    assert json.loads(path.read_text(encoding="utf-8")) == {}


def test_remove_target_asks_before_deleting_a_real_directory(tmp_path, monkeypatch):
    target = tmp_path / "qgis_mcp_plugin"
    target.mkdir()
    (target / "metadata.txt").write_text("x", encoding="utf-8")
    monkeypatch.setattr("builtins.input", lambda *a: "n")

    try:
        install._remove_target(target)
    except SystemExit:
        pass
    else:
        raise AssertionError("expected SystemExit when the user declines")
    assert target.exists()

    monkeypatch.setattr("builtins.input", lambda *a: "y")
    install._remove_target(target)
    assert not target.exists()


def test_remove_target_never_asks_for_a_symlink(tmp_path):
    link = tmp_path / "link"
    link.symlink_to(tmp_path)
    install._remove_target(link)  # input() would raise OSError under pytest
    assert not link.is_symlink()


def test_configure_client_replaces_a_non_dict_key(tmp_path, monkeypatch):
    path = tmp_path / "zed.json"
    path.write_text(json.dumps({"context_servers": ["oops"]}), encoding="utf-8")
    monkeypatch.setattr(
        install, "_client_registry", lambda: {"zed": {"path": path, "key": "context_servers"}}
    )

    install.configure_client("zed", remote=True)

    config = json.loads(path.read_text(encoding="utf-8"))
    assert config["context_servers"] == {"qgis": install._remote_entry()}


def test_backup_does_not_overwrite_an_earlier_backup(tmp_path):
    path = tmp_path / "mcp.json"
    path.write_text("first", encoding="utf-8")
    install._backup(path)
    path.write_text("second", encoding="utf-8")
    install._backup(path)

    saved = sorted(b.read_text(encoding="utf-8") for b in tmp_path.glob("mcp.json.bak*"))
    assert saved == ["first", "second"]


def test_hermes_is_offered_on_windows_only():
    expected = sys.platform == "win32"
    assert ("hermes" in install.ALL_CLIENTS) is expected
    assert ("hermes" in install._client_registry()) is expected


def test_one_malformed_config_does_not_stop_the_next_client(tmp_path, monkeypatch, capsys):
    broken = tmp_path / "broken.json"
    broken.write_text("{not json at all", encoding="utf-8")
    good = tmp_path / "good.json"
    monkeypatch.setattr(
        install,
        "_client_registry",
        lambda: {
            "broken": {"path": broken, "key": "mcpServers"},
            "good": {"path": good, "key": "mcpServers"},
        },
    )
    args = argparse.Namespace(uninstall=False, non_interactive=True, remote=True)

    install._do_clients(args, ["broken", "good"])

    config = json.loads(good.read_text(encoding="utf-8"))
    assert config["mcpServers"]["qgis"] == install._remote_entry()
    assert "Skipped broken" in capsys.readouterr().out


# ── configurator / installer client parity ──────────────────────────────────
#
# The plugin ships without install.py, so the QGIS dialog carries its own copy
# of the client list and the two drift silently.  Issue #50: codex sat in
# install.py's registry while the dialog's dropdown never offered it.  The
# dialog needs qgis to import, so these read it as source.

CONFIGURATOR = Path(__file__).resolve().parents[1] / "qgis_mcp_plugin" / "configurator.py"


def _configurator_ast():
    return ast.parse(CONFIGURATOR.read_text(encoding="utf-8"))


def _configurator_registry_clients():
    for node in ast.walk(_configurator_ast()):
        if isinstance(node, ast.FunctionDef) and node.name == "_client_config_registry":
            for sub in ast.walk(node):
                if isinstance(sub, ast.Return) and isinstance(sub.value, ast.Dict):
                    return {k.value for k in sub.value.keys if isinstance(k, ast.Constant)}
    raise AssertionError("_client_config_registry's return dict not found")


def _configurator_dropdown_clients():
    for node in ast.walk(_configurator_ast()):
        if not isinstance(node, ast.Call) or getattr(node.func, "attr", None) != "addItems":
            continue
        if not node.args or not isinstance(node.args[0], ast.List):
            continue
        # Two addItems calls exist; the mode selector's has no client names.
        names = {e.value for e in node.args[0].elts if isinstance(e, ast.Constant)}
        if "claude-code" in names:
            return names
    raise AssertionError("client_combo.addItems list not found")


def test_configurator_dropdown_matches_its_own_registry():
    assert _configurator_dropdown_clients() == _configurator_registry_clients()


def test_configurator_offers_the_same_clients_as_the_installer():
    # hermes is the one deliberate difference: install.py offers it on Windows
    # only, the dialog lists it everywhere and prints the manual steps.
    assert _configurator_dropdown_clients() - {"hermes"} == set(install.ALL_CLIENTS) - {"hermes"}


# ── review fixes ────────────────────────────────────────────────────────────


def _only(monkeypatch, name, info):
    monkeypatch.setattr(install, "_client_registry", lambda: {name: info})


def test_vscode_entry_goes_under_servers_with_a_type(tmp_path, monkeypatch):
    """VS Code's .vscode/mcp.json reads "servers"; under "mcpServers" it was ignored."""
    vscode = install._client_registry()["vscode"]
    _only(monkeypatch, "vscode", {**vscode, "path": tmp_path / "mcp.json"})

    install.configure_client("vscode", remote=True)

    config = json.loads((tmp_path / "mcp.json").read_text(encoding="utf-8"))
    assert config == {"servers": {"qgis": {"type": "stdio", **install._remote_entry()}}}


def test_unconfigure_vscode_also_removes_the_old_mcpservers_entry(tmp_path, monkeypatch):
    path = tmp_path / "mcp.json"
    old = {"mcpServers": {"qgis": {"command": "uvx"}}, "servers": {"other": {"command": "x"}}}
    path.write_text(json.dumps(old), encoding="utf-8")
    _only(monkeypatch, "vscode", {**install._client_registry()["vscode"], "path": path})

    install.unconfigure_client("vscode")

    assert json.loads(path.read_text(encoding="utf-8")) == {"servers": {"other": {"command": "x"}}}


def test_unconfigure_opencode_also_removes_the_old_windows_entry(tmp_path, monkeypatch):
    new, old = tmp_path / "new.json", tmp_path / "old.json"
    old.write_text(json.dumps({"mcp": {"qgis": {}, "other": {}}}), encoding="utf-8")
    _only(monkeypatch, "opencode", {"path": new, "key": "mcp", "legacy_paths": [old]})

    install.unconfigure_client("opencode")

    assert json.loads(old.read_text(encoding="utf-8")) == {"mcp": {"other": {}}}
    assert not new.exists()


def test_write_json_writes_through_a_symlink_and_keeps_the_mode(tmp_path):
    real = tmp_path / "dotfiles" / "mcp.json"
    real.parent.mkdir()
    real.write_text("{}", encoding="utf-8")
    real.chmod(0o600)
    link = tmp_path / "mcp.json"
    link.symlink_to(real)

    install._write_json(link, {"a": 1})

    assert link.is_symlink()
    assert json.loads(real.read_text(encoding="utf-8")) == {"a": 1}
    assert real.stat().st_mode & 0o777 == 0o600


def test_read_json_accepts_a_utf8_bom(tmp_path):
    path = tmp_path / "c.json"
    path.write_bytes(b'\xef\xbb\xbf{"mcpServers": {}}')
    assert install._read_json(path) == {"mcpServers": {}}


def test_a_non_object_config_is_skipped_not_fatal(tmp_path, monkeypatch, capsys):
    """A top-level list raised AttributeError, which _do_clients does not catch."""
    path = tmp_path / "c.json"
    path.write_text("[1]", encoding="utf-8")
    _only(monkeypatch, "cursor", {"path": path, "key": "mcpServers"})
    args = argparse.Namespace(uninstall=False, non_interactive=True, remote=True)

    install._do_clients(args, ["cursor"])

    assert "Skipped cursor" in capsys.readouterr().out
    assert path.read_text(encoding="utf-8") == "[1]"


def test_unconfigure_ignores_a_string_under_the_key(tmp_path, monkeypatch):
    path = tmp_path / "c.json"
    path.write_text(json.dumps({"mcpServers": "qgis"}), encoding="utf-8")
    _only(monkeypatch, "cursor", {"path": path, "key": "mcpServers"})

    install.unconfigure_client("cursor")

    assert json.loads(path.read_text(encoding="utf-8")) == {"mcpServers": "qgis"}


def test_jsonc_keeps_a_trailing_comma_pattern_inside_strings():
    text = '{"a": "x, }", // c\n "b": [1, "y,]",], }'
    assert json.loads(install._jsonc_to_json(text)) == {"a": "x, }", "b": [1, "y,]"]}


def test_configurator_writes_vscode_under_servers_with_a_type():
    # Same bug as install.py's: the dialog wrote "mcpServers", which VS Code ignores.
    src = (Path(__file__).parent.parent / "qgis_mcp_plugin" / "configurator.py").read_text()
    assert '"mcp.json", "key": "servers"}' in src
    assert 'if client == "vscode":\n            # VS Code keys' in src
    assert 'return {"type": "stdio", **entry}' in src


def test_non_interactive_never_deletes_a_real_plugin_directory(tmp_path):
    """--non-interactive used to imply --force and rmtree a Plugin Manager install."""
    target = tmp_path / "qgis_mcp_plugin"
    target.mkdir()
    try:
        install._remove_target(target, force=False, interactive=False)
    except SystemExit as exc:
        assert "--force" in str(exc)
    else:
        raise AssertionError("expected SystemExit")
    assert target.exists()
    install._remove_target(target, force=True, interactive=False)
    assert not target.exists()


@pytest.fixture(autouse=True)
def _recovery_dir(tmp_path_factory, monkeypatch):
    """Keep copies of replaced CLI entries out of the real home directory."""
    folder = tmp_path_factory.mktemp("recovery")
    monkeypatch.setattr(install, "_recovery_dir", lambda: folder)
    return folder


class _FakeCli:
    """Stands in for `claude mcp ...`: add refuses an existing name, like the real one."""

    def __init__(self, existing=None, add_works=True, env=""):
        self.entry = existing
        self.add_works = add_works
        self.env = env
        self.calls = []

    def __call__(self, argv, **kwargs):
        verb = argv[2]
        self.calls.append(verb)
        ok, out, err = True, "", ""
        if verb == "add":
            ok = self.entry is None and self.add_works
            if ok:
                self.entry = "new"
            elif self.entry is not None:
                err = "MCP server qgis already exists in user config"
            else:
                err = "error: invalid argument"
        elif verb == "remove":
            self.entry = None
        elif verb == "get":
            ok = self.entry is not None
            out = f"qgis:\n  command: {self.entry}\n  Environment:\n    {self.env}"
        return __import__("subprocess").CompletedProcess(argv, 0 if ok else 1, out, err)


def test_a_cli_entry_is_only_removed_when_adding_alone_failed(monkeypatch):
    cli = _FakeCli()
    monkeypatch.setattr(install.subprocess, "run", cli)
    assert install._cli_register("claude", ["-s", "user"], ["uvx", "x"]).returncode == 0
    assert cli.calls == ["add"], "nothing existed: no remove"

    cli = _FakeCli(existing="old")
    monkeypatch.setattr(install.subprocess, "run", cli)
    assert install._cli_register("claude", [], ["uvx", "x"]).returncode == 0
    assert cli.calls == ["add", "get", "remove", "add"] and cli.entry == "new"


def test_a_failed_replacement_prints_the_entry_it_removed(monkeypatch, capsys):
    cli = _FakeCli(existing="old-command", add_works=False)
    monkeypatch.setattr(install.subprocess, "run", cli)
    assert install._cli_register("codex", [], ["uvx", "x"]).returncode == 1
    assert "old-command" in capsys.readouterr().out


def test_an_add_that_fails_for_another_reason_keeps_the_existing_entry(monkeypatch):
    """Bad arguments failed the add, and the remove-then-retry deleted a working entry."""
    cli = _FakeCli(existing="old")
    monkeypatch.setattr(install.subprocess, "run", cli)

    def bad_args(argv, **kwargs):
        if argv[2] == "add":
            cli.calls.append("add")
            return __import__("subprocess").CompletedProcess(argv, 1, "", "error: unknown option")
        return cli(argv, **kwargs)

    monkeypatch.setattr(install.subprocess, "run", bad_args)
    assert install._cli_register("claude", [], ["uvx", "x"]).returncode == 1
    assert cli.calls == ["add"] and cli.entry == "old"


def test_the_printed_entry_masks_its_environment_values(monkeypatch, capsys):
    cli = _FakeCli(existing="old-command", add_works=False, env="QGIS_MCP_TOKEN=s3cret")
    monkeypatch.setattr(install.subprocess, "run", cli)
    install._cli_register("claude", [], ["uvx", "x"])
    out = capsys.readouterr().out
    assert "QGIS_MCP_TOKEN=***" in out and "s3cret" not in out


def test_a_failed_replacement_keeps_a_private_copy_of_the_entry(monkeypatch, capsys, _recovery_dir):
    """Masking the printed entry lost a token that existed only in it."""
    cli = _FakeCli(existing="old-command", add_works=False, env="QGIS_MCP_TOKEN=s3cret")
    monkeypatch.setattr(install.subprocess, "run", cli)
    install._cli_register("/usr/bin/claude", [], ["uvx", "x"])
    (copy,) = _recovery_dir.iterdir()
    assert copy.name.startswith("claude-qgis-entry-")
    assert "QGIS_MCP_TOKEN=s3cret" in copy.read_text(encoding="utf-8")
    if sys.platform != "win32":
        assert stat.S_IMODE(copy.stat().st_mode) == 0o600
    out = capsys.readouterr().out
    assert str(copy) in out and "s3cret" not in out


@pytest.mark.parametrize(
    "platform, claim", [("linux", "readable only by you"), ("win32", "folder's permissions")]
)
def test_the_privacy_claim_matches_the_platform(monkeypatch, capsys, platform, claim):
    """Windows has no 0600: who can read the copy is up to the folder's ACL."""
    monkeypatch.setattr(install.sys, "platform", platform)
    cli = _FakeCli(existing="old-command", add_works=False, env="QGIS_MCP_TOKEN=s3cret")
    monkeypatch.setattr(install.subprocess, "run", cli)
    install._cli_register("claude", [], ["uvx", "x"])
    out = capsys.readouterr().out
    assert claim in out
    if platform == "win32":
        assert "readable only by you" not in out


def test_a_successful_replacement_leaves_no_copy(monkeypatch, _recovery_dir):
    cli = _FakeCli(existing="old", env="QGIS_MCP_TOKEN=s3cret")
    monkeypatch.setattr(install.subprocess, "run", cli)
    assert install._cli_register("claude", [], ["uvx", "x"]).returncode == 0
    assert cli.entry == "new"
    assert not list(_recovery_dir.iterdir())


def test_a_copy_that_cannot_be_deleted_is_reported(monkeypatch, capsys, _recovery_dir):
    """The delete error was suppressed, so a copy holding the token stayed without notice."""
    cli = _FakeCli(existing="old", env="QGIS_MCP_TOKEN=s3cret")
    monkeypatch.setattr(install.subprocess, "run", cli)

    def locked(self, missing_ok=False):
        raise PermissionError("file in use")

    monkeypatch.setattr(install.Path, "unlink", locked)
    assert install._cli_register("claude", [], ["uvx", "x"]).returncode == 0
    (copy,) = _recovery_dir.iterdir()
    out = capsys.readouterr().out
    assert f"Could not delete {copy}" in out and "s3cret" not in out


def test_the_entry_is_not_removed_when_no_copy_can_be_saved(monkeypatch, capsys):
    cli = _FakeCli(existing="old")
    monkeypatch.setattr(install.subprocess, "run", cli)

    def cannot_save(cli_name, entry):
        raise PermissionError("read-only home")

    monkeypatch.setattr(install, "_save_entry_copy", cannot_save)
    assert install._cli_register("claude", [], ["uvx", "x"]).returncode == 1
    assert cli.calls == ["add", "get"] and cli.entry == "old"
    assert "Left the existing qgis entry in place" in capsys.readouterr().out


def test_a_failed_remove_drops_the_copy_and_does_not_retry(monkeypatch, capsys, _recovery_dir):
    cli = _FakeCli(existing="old")

    def remove_fails(argv, **kwargs):
        if argv[2] == "remove":
            cli.calls.append("remove")
            return __import__("subprocess").CompletedProcess(argv, 1, "", "error: locked")
        return cli(argv, **kwargs)

    monkeypatch.setattr(install.subprocess, "run", remove_fails)
    assert install._cli_register("claude", [], ["uvx", "x"]).returncode == 1
    assert cli.calls == ["add", "get", "remove"] and cli.entry == "old"
    assert not list(_recovery_dir.iterdir())
    assert "was removed" not in capsys.readouterr().out


@pytest.mark.parametrize(
    "line, secret",
    [
        ("AUTH_HEADER=Bearer secret-token", "secret-token"),
        ("api_key=k3y", "k3y"),
        ("_TOKEN=t0k", "t0k"),
    ],
)
def test_masking_covers_lowercase_names_and_values_with_spaces(line, secret):
    masked = install._mask_env_values(f"Environment:\n    {line}\nType: stdio")
    assert secret not in masked and "=***" in masked and "Type: stdio" in masked


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX modes")
def test_write_json_never_leaves_the_config_readable_by_others(tmp_path, monkeypatch):
    path = tmp_path / "config.json"
    stale = tmp_path / "config.json.tmp"
    stale.write_text("left over")
    stale.chmod(0o644)
    modes = []
    real_fdopen = install.os.fdopen

    def fdopen(fd, *args, **kwargs):
        modes.append(stat.S_IMODE(os.fstat(fd).st_mode))
        return real_fdopen(fd, *args, **kwargs)

    monkeypatch.setattr(install.os, "fdopen", fdopen)
    install._write_json(path, {"env": {"API_KEY": "k"}})
    assert modes == [0o600]
    assert json.loads(path.read_text()) == {"env": {"API_KEY": "k"}}
    # Another writer's staging file at the old fixed name is not touched.
    assert stale.read_text() == "left over"


# ── Mistral Vibe (CLI-shaped client) ────────────────────────────────────────


def test_vibe_is_offered_as_a_cli_client():
    registry = install._client_registry()
    assert "vibe" in install.ALL_CLIENTS
    assert registry["vibe"] == {"print_only": True, "entry_format": "vibe_cli", "cli": "vibe"}


def test_vibe_add_argv_puts_flag_values_in_the_equals_form():
    argv = install._vibe_add_argv(
        "uvx", ["--from", "https://example.com/qgis.zip", "qgis-mcp-server"]
    )
    assert argv == [
        "mcp",
        "add",
        "qgis",
        "--transport",
        "stdio",
        "--command",
        "uvx",
        "--arg=--from",
        "--arg",
        "https://example.com/qgis.zip",
        "--arg",
        "qgis-mcp-server",
    ]


def test_configure_vibe_runs_vibe_mcp_add_when_the_cli_is_present(monkeypatch):
    runs = []

    def fake_run(argv, **kwargs):
        runs.append(argv)
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    monkeypatch.setattr(
        install.shutil, "which", lambda name: "/usr/bin/vibe" if name == "vibe" else None
    )
    monkeypatch.setattr(install.subprocess, "run", fake_run)

    install.configure_client("vibe", remote=True)

    assert runs == [
        [
            "/usr/bin/vibe",
            *install._vibe_add_argv("uvx", ["--from", install.GITHUB_URL, "qgis-mcp-server"]),
        ]
    ]


def test_configure_vibe_prints_the_manual_steps_without_the_cli(monkeypatch, capsys):
    monkeypatch.setattr(install.shutil, "which", lambda name: None)

    install.configure_client("vibe", remote=True)

    out = capsys.readouterr().out
    assert "vibe mcp add qgis --transport stdio" in out
    assert "[[mcp_servers]]" in out
    assert 'name = "qgis"' in out
    command, *args = install._cli_server_argv(True)
    assert f'command = "{command}"' in out
    assert f"args = {json.dumps(args)}" in out


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX quoting")
def test_vibe_quotes_a_path_for_vibe_and_then_for_the_shell():
    command = "/opt/My Tools/$HOME/uv"
    args = ["--directory", "/tmp/user$HOME/qgis-mcp"]

    words = shlex.split(install._vibe_command_text(command, args))
    # One level of quoting is the shell's; Vibe splits what is left.
    assert shlex.split(words[words.index("--command") + 1]) == [command]
    assert words[-1] == args[-1]
    assert "'/tmp/user$HOME/qgis-mcp'" in install._vibe_command_text(command, args)

    block = install._vibe_toml_block(command, args)
    value = json.loads(block.split("command = ")[1].split("\n")[0])
    assert shlex.split(value) == [command]


def test_unconfigure_vibe_reports_a_failed_removal(monkeypatch, capsys):
    monkeypatch.setattr(install.shutil, "which", lambda name: "/usr/bin/vibe")
    monkeypatch.setattr(
        install.subprocess,
        "run",
        lambda argv, **kwargs: subprocess.CompletedProcess(argv, 1, "", "permission denied"),
    )

    install.unconfigure_client("vibe")

    assert "Failed to remove qgis from Mistral Vibe: permission denied" in capsys.readouterr().out


def test_unconfigure_vibe_without_the_cli_points_at_the_toml_file(monkeypatch, capsys):
    monkeypatch.setattr(install.shutil, "which", lambda name: None)

    install.unconfigure_client("vibe")

    assert "~/.vibe/config.toml" in capsys.readouterr().out


def test_configurator_registers_vibe_as_a_cli_client():
    src = CONFIGURATOR.read_text(encoding="utf-8")
    assert '"entry_format": "vibe_cli"' in src
    assert '"cli": "vibe"' in src


def test_antigravity_config_uses_shared_mcp_config_path():
    registry = install._client_registry()
    home = install._home()
    assert "antigravity" in install.ALL_CLIENTS
    assert registry["antigravity"] == {
        "path": home / ".gemini" / "config" / "mcp_config.json",
        "key": "mcpServers",
    }
    assert registry["gemini"] == {
        "path": home / ".gemini" / "settings.json",
        "key": "mcpServers",
    }


def test_configurator_registers_antigravity_with_shared_path():
    src = CONFIGURATOR.read_text(encoding="utf-8")
    assert 'antigravity_cfg = home / ".gemini" / "config" / "mcp_config.json"' in src
    assert '"antigravity": {"path": antigravity_cfg, "key": "mcpServers"}' in src


def test_configure_antigravity_merges_existing_servers_and_preserves_env(tmp_path, monkeypatch):
    path = tmp_path / ".gemini" / "config" / "mcp_config.json"
    path.parent.mkdir(parents=True)
    path.write_text(
        json.dumps(
            {
                "mcpServers": {
                    "keepme": {"url": "https://example.com/mcp"},
                    "qgis": {"command": "uvx", "args": [], "env": {"QGIS_MCP_TOKEN": "s"}},
                }
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        install,
        "_client_registry",
        lambda: {"antigravity": {"path": path, "key": "mcpServers"}},
    )

    install.configure_client("antigravity", remote=True)

    config = json.loads(path.read_text(encoding="utf-8"))
    assert config["mcpServers"]["keepme"] == {"url": "https://example.com/mcp"}
    assert config["mcpServers"]["qgis"] == {
        **install._remote_entry(),
        "env": {"QGIS_MCP_TOKEN": "s"},
    }
