"""execute_code and execute_processing_batch time budgets against a stubbed qgis (#43).

Both run synchronously inside QGIS's event loop under a 60s client socket timeout. Past
that the client gives up while QGIS keeps working and the result is lost for good, so the
plugin has to give up first and say why, the way execute_processing already does.
"""

import sys
import time

import pytest


@pytest.fixture
def system(plugin_handlers):
    class Server(plugin_handlers.system.SystemHandlers):
        LOG_TAG = "test"
        iface = None

    return Server()


def test_execute_code_reports_elapsed(system):
    result = system.execute_code("print('hi')")
    assert result["executed"] is True
    assert result["stdout"] == "hi\n"
    assert 0 <= result["elapsed"] < 5


def test_execute_code_stops_a_runaway_loop_at_the_deadline(system):
    started = time.monotonic()
    result = system.execute_code("print('before')\nwhile True:\n    pass\n", timeout=0.3)
    assert time.monotonic() - started < 5
    assert result["executed"] is False
    assert result["timed_out"] is True
    assert "0.3s" in result["error"] and "timeout" in result["error"]
    assert result["stdout"] == "before\n", "output printed before the deadline must survive"
    assert result["elapsed"] >= 0.3


def test_execute_code_deadline_reaches_loops_inside_script_functions(system):
    code = "def spin():\n    while True:\n        pass\n\nspin()\n"
    assert system.execute_code(code, timeout=0.3)["timed_out"] is True


def test_execute_code_cuts_the_line_after_a_blocking_call(system):
    """A blocking call cannot be interrupted; the script stops at the next line instead."""
    result = system.execute_code("import time\ntime.sleep(0.3)\nprint('late')\n", timeout=0.1)
    assert result["timed_out"] is True
    assert result["stdout"] == ""
    assert result["elapsed"] >= 0.3


def test_execute_code_that_finishes_late_is_not_reported_cancelled(system):
    result = system.execute_code("import time\ntime.sleep(0.3)\n", timeout=0.1)
    assert result["executed"] is True
    assert "timed_out" not in result
    assert result["elapsed"] >= 0.3


def test_execute_code_restores_the_trace_function(system):
    before = sys.gettrace()
    system.execute_code("x = 1")
    system.execute_code("while True: pass", timeout=0.1)
    assert sys.gettrace() is before


def test_execute_code_errors_still_carry_elapsed(system):
    result = system.execute_code("1/0")
    assert result["executed"] is False
    assert "ZeroDivisionError" in result["traceback"]
    assert "elapsed" in result


def test_execute_code_deadline_survives_a_script_catching_exception(system):
    """Python unsets a trace function that raised, so a caught deadline never fired again."""
    code = (
        "try:\n    while True:\n        pass\nexcept Exception:\n    print('swallowed')\n"
        "import time\nt = time.monotonic()\nwhile time.monotonic() - t < 2:\n    pass\n"
    )
    result = system.execute_code(code, timeout=0.1)
    assert result["timed_out"] is True
    assert result["stdout"] == ""


@pytest.mark.parametrize(
    "handler", ["except:", "except BaseException:", "except (ValueError, BaseException) as e:"]
)
def test_execute_code_deadline_survives_a_handler_catching_base_exception(system, handler):
    code = (
        f"try:\n    while True:\n        pass\n{handler}\n    print('swallowed')\n"
        "while True:\n    pass\n"
    )
    result = system.execute_code(code, timeout=0.1)
    assert result["timed_out"] is True
    assert result["stdout"] == ""


def test_execute_code_bare_except_still_catches_ordinary_errors(system):
    result = system.execute_code("try:\n    1 / 0\nexcept:\n    print('caught')\n")
    assert result["executed"] is True
    assert result["stdout"] == "caught\n"


def test_execute_code_reports_a_deadline_it_could_not_stop_as_timed_out(system):
    code = (
        "import contextlib, time\nwith contextlib.suppress(BaseException):\n"
        "    while True:\n        pass\nprint('after')\n"
    )
    result = system.execute_code(code, timeout=0.1)
    assert result["timed_out"] is True


@pytest.mark.parametrize("code", ["import sys\nsys.exit(3)\n", "raise SystemExit\n"])
def test_execute_code_exit_is_reported_not_raised(system, code):
    """Escaping the dispatch timer's slot, SystemExit terminates QGIS itself."""
    result = system.execute_code(code)
    assert result["executed"] is False
    assert "exit" in result["error"]


@pytest.fixture
def processing(plugin_handlers, monkeypatch):
    class Server(plugin_handlers.processing.ProcessingHandlers):
        LOG_TAG = "test"

    server = Server()
    budgets = []

    def slow_run(algorithm, params, feedback=None, context=None):
        budgets.append(feedback.budget)
        time.sleep(params["sleep"])
        return {"OUTPUT": params["sleep"]}

    monkeypatch.setattr(server, "_run_alg", slow_run)
    return server, budgets


def test_batch_skips_the_runs_that_would_start_after_the_budget(processing):
    server, budgets = processing
    result = server.execute_processing_batch("native:buffer", [{"sleep": 0.2}] * 4, timeout=0.3)
    assert [r["status"] for r in result["results"]] == ["success", "success", "skipped", "skipped"]
    assert result["count"] == 4
    assert result["timed_out"] is True
    assert "0.3s" in result["results"][2]["message"]
    assert 0 < budgets[1] < 0.15, "a run only gets what is left of the batch budget"


def test_batch_default_budget_is_the_processing_timeout(processing):
    server, budgets = processing
    result = server.execute_processing_batch("native:buffer", [{"sleep": 0}] * 2)
    assert [r["status"] for r in result["results"]] == ["success", "success"]
    assert "timed_out" not in result
    assert budgets[0] == pytest.approx(server._PROCESSING_TIMEOUT, abs=0.1)


def test_plugin_info_finds_the_plugin_folder(system, plugin_handlers, monkeypatch, tmp_path):
    # pluginMetadata(name, "path") is no metadata key: QGIS answered "__error__".
    mod = plugin_handlers.system
    (tmp_path / "demo").mkdir()
    monkeypatch.setattr(mod, "available_plugins", ["demo"])
    monkeypatch.setattr(mod, "active_plugins", ["demo"])
    monkeypatch.setattr(mod, "plugin_paths", [str(tmp_path / "elsewhere"), str(tmp_path)])
    monkeypatch.setattr(
        mod, "pluginMetadata", lambda name, key: "1.0" if key == "version" else "__error__"
    )

    info = system.get_plugin_info("demo")

    assert info["path"] == str(tmp_path / "demo")
    assert info["version"] == "1.0"
    assert info["author"] == ""
    listed = system.list_plugins()["plugins"]
    assert listed == [
        {"name": "demo", "enabled": True, "version": "1.0", "path": str(tmp_path / "demo")}
    ]


@pytest.mark.parametrize("timeout", ["nan", float("nan"), float("inf"), "inf", 0, -1, "abc", True])
def test_execute_code_refuses_a_timeout_that_would_switch_the_deadline_off(
    system, plugin_handlers, timeout
):
    with pytest.raises(plugin_handlers.system.CommandError, match="timeout must be"):
        system.execute_code("print('ran')", timeout=timeout)


def test_execute_code_deadline_survives_except_builtins_base_exception(system):
    """`except builtins.BaseException` slipped past the rewrite and froze the loop after it."""
    code = (
        "import builtins\n"
        "try:\n"
        "    while True:\n"
        "        pass\n"
        "except builtins.BaseException:\n"
        "    pass\n"
        "while True:\n"
        "    pass\n"
    )
    started = time.monotonic()
    result = system.execute_code(code, timeout=0.3)
    assert time.monotonic() - started < 5
    assert result["timed_out"] is True
