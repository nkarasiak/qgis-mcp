"""The test suite must leave the user's real server log alone."""

import logging
import os
import subprocess
import sys
from logging.handlers import RotatingFileHandler

import qgis_mcp.server as srv

DEFAULT_LOG = os.path.expanduser(os.path.join("~", ".local", "share", "qgis-mcp", "server.log"))


def _file_handlers():
    return [h for h in srv.logger.handlers if isinstance(h, logging.FileHandler)]


def _snapshot(path):
    try:
        st = os.stat(path)
    except FileNotFoundError:
        return None
    return (st.st_size, st.st_mtime_ns)


def test_the_suite_runs_with_file_logging_off():
    """conftest disables file logging before qgis_mcp.server is first imported."""
    assert os.environ["QGIS_MCP_LOG_FILE"] == ""
    assert _file_handlers() == []


def test_server_warnings_do_not_reach_the_default_log():
    """What the connection tests log (fake instances, refusals) stays out of the real file."""
    before = _snapshot(DEFAULT_LOG)
    srv.logger.warning("test_logging: this line must not reach %s", DEFAULT_LOG)
    for handler in srv.logger.handlers:
        handler.flush()
    assert _snapshot(DEFAULT_LOG) == before


def test_a_subprocess_inherits_the_setting(tmp_path):
    """Tests that import the server in a child process do not create a log under HOME."""
    env = {
        **os.environ,
        "HOME": str(tmp_path),
        "USERPROFILE": str(tmp_path),
        "PYTHONPATH": os.path.join(os.path.dirname(__file__), "..", "src"),
    }
    proc = subprocess.run(
        [sys.executable, "-c", "import qgis_mcp.server"],
        env=env,
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, proc.stderr
    assert not (tmp_path / ".local").exists()


def test_a_configured_log_file_still_works(tmp_path, monkeypatch):
    """QGIS_MCP_LOG_FILE pointing somewhere gets the log there, and only there."""
    target = tmp_path / "logs" / "server.log"
    monkeypatch.setenv("QGIS_MCP_LOG_FILE", str(target))
    try:
        logger = srv._setup_logging()
        handlers = [h for h in logger.handlers if isinstance(h, RotatingFileHandler)]
        assert [h.baseFilename for h in handlers] == [str(target)]
        logger.warning("written to the configured file")
        for handler in handlers:
            handler.flush()
        assert "written to the configured file" in target.read_text()
    finally:
        for handler in _file_handlers():
            handler.close()
        monkeypatch.setenv("QGIS_MCP_LOG_FILE", "")
        srv._setup_logging()
    assert _file_handlers() == []
