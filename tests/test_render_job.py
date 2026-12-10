"""_run_render_job must not wait out its timeout on a job that can't run.

QGIS finishes a QgsMapRendererParallelJob inside start() when its settings are
not valid (checked against QGIS 3.44: a canvas that has never been drawn has a
null extent). The finished signal then fired before loop.exec(), and every
render on such a canvas waited the whole 55 s before failing.
"""

import pytest


class Settings:
    def __init__(self, valid):
        self.valid = valid

    def hasValidSettings(self):
        return self.valid


class Signal:
    def __init__(self):
        self.slots = []

    def connect(self, slot):
        self.slots.append(slot)

    def emit(self):
        for slot in self.slots:
            slot()


class Loop:
    runs = 0

    def quit(self):
        pass

    def exec(self):
        Loop.runs += 1


class Timer:
    def __init__(self):
        self.timeout = Signal()

    def setSingleShot(self, _):
        pass

    def start(self, _):
        pass

    def stop(self):
        pass


def make_job(finishes_in_start):
    class Job:
        created = 0

        def __init__(self, settings):
            Job.created += 1
            self.finished = Signal()
            self.active = False

        def start(self):
            if finishes_in_start:
                self.finished.emit()
            else:
                self.active = True

        def isActive(self):
            return self.active

    return Job


@pytest.fixture
def canvas(plugin_handlers, monkeypatch):
    mod = plugin_handlers.canvas
    monkeypatch.setattr(mod, "QEventLoop", Loop)
    monkeypatch.setattr(mod, "QTimer", Timer)
    Loop.runs = 0
    return mod


def test_settings_qgis_cannot_render_are_refused_at_once(canvas, monkeypatch):
    job = make_job(finishes_in_start=True)
    monkeypatch.setattr(canvas, "QgsMapRendererParallelJob", job)
    with pytest.raises(canvas.CommandError, match="Nothing to render"):
        canvas.CanvasHandlers()._run_render_job(Settings(valid=False))
    assert job.created == 0
    assert Loop.runs == 0


def test_a_job_that_finishes_inside_start_is_not_waited_on(canvas, monkeypatch):
    monkeypatch.setattr(canvas, "QgsMapRendererParallelJob", make_job(finishes_in_start=True))
    canvas.CanvasHandlers()._run_render_job(Settings(valid=True))
    assert Loop.runs == 0


def test_a_running_job_is_still_waited_on(canvas, monkeypatch):
    monkeypatch.setattr(canvas, "QgsMapRendererParallelJob", make_job(finishes_in_start=False))
    canvas.CanvasHandlers()._run_render_job(Settings(valid=True))
    assert Loop.runs == 1
