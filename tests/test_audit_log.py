"""Audit log (QGIS_MCP_AUDIT_LOG): one line per command, never its data.

Written by the plugin, so it records direct socket clients and batch entries as
well as the MCP server's calls. Off unless set.
"""

import json

import pytest
from test_wire import wire

SECRET = "attribute-value-that-must-not-be-logged"


def _lines(path):
    return [json.loads(line) for line in path.read_text().splitlines()]


# ---------------------------------------------------------------------------
# The helpers (wire.py, no QGIS)
# ---------------------------------------------------------------------------


def test_off_unless_set(tmp_path):
    assert wire.audit_log_path({}) is None
    assert wire.audit_log_path({"QGIS_MCP_AUDIT_LOG": "  "}) is None
    assert wire.audit_log_path({"QGIS_MCP_AUDIT_LOG": str(tmp_path / "a.log")}) == str(
        tmp_path / "a.log"
    )


def test_a_line_has_exactly_four_fields():
    record = json.loads(wire.audit_line("ping", "success", 0.0123, when=0))
    assert set(record) == {"ts", "command", "outcome", "ms"}
    assert record["command"] == "ping" and record["outcome"] == "success" and record["ms"] == 12


@pytest.mark.parametrize("name", [None, 42, ["x"], "x" * 65])
def test_an_odd_command_name_is_recorded_as_invalid(name):
    assert json.loads(wire.audit_line(name, "error", 0))["command"] == "<invalid>"


def test_a_crafted_name_stays_on_one_line():
    assert "\n" not in wire.audit_line("ping\n{fake}", "error", 0)


def test_a_name_outside_the_known_commands_is_recorded_as_unknown():
    known = {"ping"}
    assert json.loads(wire.audit_line("ping", "success", 0, known=known))["command"] == "ping"
    record = json.loads(wire.audit_line("customer Alice, 12 Example Rd", "error", 0, known=known))
    assert record["command"] == "<unknown>"


def test_append_rotates_past_the_size(tmp_path):
    path = str(tmp_path / "audit.log")
    for _ in range(3):
        assert wire.append_audit(path, "x" * 10, max_bytes=15) is None

    assert (tmp_path / "audit.log.1").read_text() == "x" * 10 + "\n" + "x" * 10 + "\n"
    assert (tmp_path / "audit.log").read_text() == "x" * 10 + "\n"


def test_append_creates_the_folder(tmp_path):
    path = tmp_path / "new" / "folder" / "audit.log"
    assert wire.append_audit(str(path), "line") is None
    assert path.read_text() == "line\n"


def test_append_returns_the_error_instead_of_raising(tmp_path):
    blocker = tmp_path / "a-file"
    blocker.write_text("")
    assert isinstance(wire.append_audit(str(blocker / "audit.log"), "line"), OSError)


# ---------------------------------------------------------------------------
# The plugin
# ---------------------------------------------------------------------------


@pytest.fixture
def plugin(plugin_handlers, monkeypatch):
    for name in ("QGIS_MCP_AUDIT_LOG", "QGIS_MCP_MODE", "QGIS_MCP_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    import qgis_mcp_plugin.server as mod

    return mod


@pytest.fixture
def audit(tmp_path, monkeypatch):
    path = tmp_path / "audit.log"
    monkeypatch.setenv("QGIS_MCP_AUDIT_LOG", str(path))
    return path


@pytest.fixture
def server(plugin):
    return plugin.QgisMCPServer()


def test_nothing_is_written_when_off(server, tmp_path):
    server._dispatch({"type": "ping"})
    assert list(tmp_path.iterdir()) == []


def test_success_and_error(server, audit):
    server._dispatch({"type": "ping"})
    server._dispatch({"type": "no_such_command"})
    server._dispatch({"type": "set_project_variable", "params": {"nope": 1}})

    assert [(r["command"], r["outcome"]) for r in _lines(audit)] == [
        ("ping", "success"),
        ("<unknown>", "error"),
        ("set_project_variable", "error"),
    ]


def test_parameters_and_results_are_never_written(server, audit):
    server._dispatch({"type": "set_project_variable", "params": {"key": "k", "value": SECRET}})
    server._dispatch({"type": "get_project_variables"})

    text = audit.read_text()
    assert SECRET not in text
    assert all(set(r) == {"ts", "command", "outcome", "ms"} for r in _lines(audit))


def test_a_script_that_raised_is_an_error(server, audit):
    server.execute_code = lambda code, **kw: {"executed": False, "error": "boom"}
    server._signatures.pop("execute_code", None)

    server._dispatch({"type": "execute_code", "params": {"code": "1/0"}})

    assert _lines(audit)[-1]["outcome"] == "error"


def test_restricted_refusals_are_marked_refused(server, audit, monkeypatch):
    monkeypatch.setattr(server, "_allowed", frozenset({"ping"}))

    server._dispatch({"type": "set_project_variable", "params": {"key": "k", "value": "v"}})

    last = _lines(audit)[-1]
    assert (last["command"], last["outcome"]) == ("set_project_variable", "refused")


def test_each_batch_entry_gets_a_line(server, audit):
    server._dispatch(
        {"type": "batch", "params": {"commands": [{"type": "ping"}, {"type": "nope"}]}}
    )

    assert [(r["command"], r["outcome"]) for r in _lines(audit)] == [
        ("ping", "success"),
        ("<unknown>", "error"),
        ("batch", "success"),
    ]


def test_batch_entries_refused_by_batch_itself_get_a_line(server, audit):
    entries = ["not an object", {"type": 42}, {"type": "execute_code", "params": {"code": "1"}}]
    server._dispatch({"type": "batch", "params": {"commands": entries}})

    assert [(r["command"], r["outcome"]) for r in _lines(audit)] == [
        ("<invalid>", "error"),
        ("<invalid>", "error"),
        ("execute_code", "refused"),
        ("batch", "success"),
    ]


def test_free_text_in_the_command_name_is_never_written(server, audit, monkeypatch):
    server._dispatch({"type": SECRET[:60]})
    monkeypatch.setenv("QGIS_MCP_TOKEN", "right")
    server.execute_command({"type": SECRET[:60], "token": "wrong"})

    assert SECRET[:20] not in audit.read_text()
    assert [r["command"] for r in _lines(audit)] == ["<unknown>", "<unknown>"]


def test_a_wrong_token_is_logged_as_auth_failed(server, audit, monkeypatch):
    monkeypatch.setenv("QGIS_MCP_TOKEN", "right")

    server.execute_command({"type": "ping", "token": "wrong"})
    server.execute_command({"type": "ping", "token": "right"})

    assert [(r["command"], r["outcome"]) for r in _lines(audit)] == [
        ("ping", "auth_failed"),
        ("ping", "success"),
    ]


def test_an_unwritable_log_never_fails_the_command(server, tmp_path, monkeypatch, plugin):
    blocker = tmp_path / "a-file"
    blocker.write_text("")
    monkeypatch.setenv("QGIS_MCP_AUDIT_LOG", str(blocker / "audit.log"))
    logged = []
    monkeypatch.setattr(plugin.QgsMessageLog, "logMessage", lambda msg, *a, **k: logged.append(msg))

    assert server._dispatch({"type": "ping"})["status"] == "success"
    assert server._dispatch({"type": "ping"})["status"] == "success"
    assert sum("Could not write the audit log" in m for m in logged) == 1, "said once, not per call"


def test_diagnose_reports_the_path(server, audit):
    checks = server._dispatch({"type": "diagnose"})["result"]["checks"]
    assert {"name": "audit_log", "status": "ok", "detail": str(audit)} in checks


def test_rotation_keeps_five_older_files(tmp_path):
    path = str(tmp_path / "audit.log")
    for i in range(8):
        wire.append_audit(path, f"line{i}", max_bytes=1)
    assert (tmp_path / "audit.log").read_text() == "line7\n"
    assert (tmp_path / "audit.log.1").read_text() == "line6\n"
    assert (tmp_path / "audit.log.5").read_text() == "line2\n"
    assert not (tmp_path / "audit.log.6").exists()


def test_auth_failures_are_rate_limited_and_counted(server, audit, monkeypatch, plugin):
    """A token-less peer reconnecting forever wrote one line per failure."""
    monkeypatch.setenv("QGIS_MCP_TOKEN", "right")
    clock = [100.0]
    monkeypatch.setattr(plugin.time, "monotonic", lambda: clock[0])
    for _ in range(50):
        server.execute_command({"type": "ping", "token": "wrong"})
    clock[0] += 1.5
    server.execute_command({"type": "ping", "token": "wrong"})
    server.execute_command({"type": "ping", "token": "right"})

    lines = _lines(audit)
    assert [r["outcome"] for r in lines] == ["auth_failed", "auth_failed", "success"]
    assert "suppressed" not in lines[0] and lines[1]["suppressed"] == 49
