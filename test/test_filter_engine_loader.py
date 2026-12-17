"""``FilterEngineLoader``: only the newest load reaches the engine.

A load is replaced when the profile switches, the data changes or a sent
history read fails. The replaced load cannot be stopped (its query blocks), so
it still finishes. It must neither install its snapshot nor report
``finished``: started before a send, its snapshot would let the campaign Load
pick firms that were just mailed. The engine builds the snapshot on the
loader thread and installs it on the GUI thread only for the current load.

Uses a QCoreApplication with manual event pumping; the engine is a stand-in
whose builds wait for the test to release them.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from types import SimpleNamespace

import pytest
from PyQt6.QtCore import QCoreApplication

from workers.filter_engine_loader import FilterEngineLoader

DB = SimpleNamespace(name="no settings: the loader uses it as it is")


@pytest.fixture(scope="module")
def qapp() -> QCoreApplication:
    """The Qt application that delivers the loader's queued signals."""
    return QCoreApplication.instance() or QCoreApplication([])


def _pump(qapp: QCoreApplication, condition: Callable[[], bool], timeout: float = 5.0) -> None:
    """Process events until *condition()* holds."""
    deadline = time.monotonic() + timeout
    while not condition():
        qapp.processEvents()
        if time.monotonic() > deadline:
            raise TimeoutError("condition not met while pumping events")
        time.sleep(0.005)


def _settle(qapp: QCoreApplication, seconds: float = 0.2) -> None:
    """Process events for a while, so a late signal would arrive."""
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        qapp.processEvents()
        time.sleep(0.005)


class GatedEngine:
    """Builds one snapshot per profile once the test opens its gate."""

    def __init__(self, *profiles: str) -> None:
        """Close a gate per profile.

        Args:
            profiles: The profile ids the loads will use.
        """
        self.gates = {profile: threading.Event() for profile in profiles}
        self.fail: set[str] = set()
        self.built: list[str] = []
        self.installed: list[object] = []

    def build_context(self, db: object, profile_id: str) -> str:
        assert self.gates[profile_id].wait(10)
        self.built.append(profile_id)
        if profile_id in self.fail:
            raise RuntimeError(f"{profile_id} failed")
        return f"snapshot-{profile_id}"

    def install(self, ctx: object) -> None:
        self.installed.append(ctx)


@pytest.fixture()
def loads(qapp: QCoreApplication) -> SimpleNamespace:
    """L1 started, then L2 started for the post-send state; nothing finished yet."""
    engine = GatedEngine("before-send", "after-send")
    loader = FilterEngineLoader(engine, DB, "before-send")
    seen = SimpleNamespace(engine=engine, loader=loader, finished=0, errors=[], qapp=qapp)

    def count_finished() -> None:
        seen.finished += 1

    loader.finished.connect(count_finished)
    loader.load_error.connect(seen.errors.append)
    loader.start()  # L1 reads the history before the send
    loader.update_params(DB, "after-send")
    loader.start()  # a send was recorded: L2
    yield seen
    for gate in engine.gates.values():
        gate.set()
    _pump(qapp, lambda: not loader._running)  # no thread outlives the test


def test_a_replaced_load_that_ends_first_is_dropped(loads) -> None:
    """L1 ends between L2's start and its end."""
    loads.engine.gates["before-send"].set()
    _pump(loads.qapp, lambda: loads.engine.built == ["before-send"])
    _settle(loads.qapp)

    assert loads.engine.installed == []
    assert loads.finished == 0
    assert loads.loader.is_loading()

    loads.engine.gates["after-send"].set()
    _pump(loads.qapp, lambda: loads.finished == 1)
    assert loads.engine.installed == ["snapshot-after-send"]


def test_a_replaced_load_that_ends_last_is_dropped(loads) -> None:
    loads.engine.gates["after-send"].set()
    _pump(loads.qapp, lambda: loads.finished == 1)
    loads.engine.gates["before-send"].set()
    _pump(loads.qapp, lambda: len(loads.engine.built) == 2)
    _settle(loads.qapp)

    assert loads.engine.installed == ["snapshot-after-send"]
    assert loads.finished == 1


def test_a_replaced_load_that_fails_is_dropped(loads) -> None:
    loads.engine.fail.add("before-send")
    loads.engine.gates["before-send"].set()
    _pump(loads.qapp, lambda: loads.engine.built == ["before-send"])
    _settle(loads.qapp)

    assert loads.errors == [] and loads.engine.installed == []
    assert loads.loader.is_loading()


def test_the_current_load_that_fails_marks_the_engine_unloaded(loads) -> None:
    loads.engine.fail.add("after-send")
    loads.engine.gates["after-send"].set()
    _pump(loads.qapp, lambda: loads.errors == ["after-send failed"])

    assert loads.engine.installed == [None]
    assert loads.finished == 0


def test_is_loading_ends_with_the_current_load(loads) -> None:
    """A replaced thread that ends does not make the loader look idle."""
    loads.engine.gates["before-send"].set()
    _pump(loads.qapp, lambda: loads.engine.built == ["before-send"])
    _settle(loads.qapp)
    assert loads.loader.is_loading()
    loads.engine.gates["after-send"].set()
    _pump(loads.qapp, lambda: not loads.loader.is_loading())


def test_wait_returns_once_every_load_thread_has_ended(qapp) -> None:
    """The window waits here on close: Qt aborts when it destroys a running thread.

    The GUI thread blocks in ``wait()`` and processes no events, so the load
    thread must end without it.
    """
    engine = GatedEngine("first", "second")
    loader = FilterEngineLoader(engine, DB, "first")
    loader.start()
    loader.update_params(DB, "second")
    loader.start()  # the first load is replaced and still runs
    threads = [thread for thread, *_ in loader._running]
    for gate in engine.gates.values():
        threading.Timer(0.1, gate.set).start()

    assert loader.wait(5000)
    assert not any(thread.isRunning() for thread in threads)
    _pump(qapp, lambda: not loader._running)


def test_wait_without_a_load_returns_at_once() -> None:
    loader = FilterEngineLoader(GatedEngine(), DB, "p1")
    assert loader.wait(0)


def test_a_load_that_ends_without_a_report_ends_the_loading(qapp) -> None:
    """Its thread ended, but neither ``built`` nor ``error`` reached the loader.

    ``is_loading()`` stayed True for good, so the busy bar, the WZ refresh and
    every Load waiting for the engine stayed too. The load now counts as failed.
    """
    engine = GatedEngine("p1")
    loader = FilterEngineLoader(engine, DB, "p1")
    errors: list[str] = []
    loader.load_error.connect(errors.append)
    loader.start()
    [(_thread, worker, *_)] = loader._running
    worker.built.disconnect()  # the report is lost: the thread still ends
    engine.gates["p1"].set()
    _pump(qapp, lambda: not loader._running)

    assert not loader.is_loading()
    assert engine.installed == [None]
    assert errors == ["the load thread ended without a result"]


def test_a_replaced_load_that_ends_without_a_report_changes_nothing(qapp) -> None:
    engine = GatedEngine("old", "new")
    loader = FilterEngineLoader(engine, DB, "old")
    errors: list[str] = []
    loader.load_error.connect(errors.append)
    loader.start()
    [(_thread, old_worker, *_)] = loader._running
    old_worker.built.disconnect()
    loader.update_params(DB, "new")
    loader.start()
    engine.gates["old"].set()
    _pump(qapp, lambda: len(loader._running) == 1)
    _settle(qapp)

    assert loader.is_loading() and errors == [] and engine.installed == []
    engine.gates["new"].set()
    _pump(qapp, lambda: not loader._running)
    assert engine.installed == ["snapshot-new"]


@pytest.mark.parametrize("has_loader", [True, False])
def test_the_main_window_waits_for_the_engine_loads_on_close(has_loader: bool) -> None:
    """Regression: closing during rapid reloads destroyed running load threads."""
    from unittest.mock import MagicMock

    from ui.main_window import MainWindow

    host = MagicMock()
    host.campaign_registry.has_active_sessions.return_value = False
    host._reply_watch_worker = None
    if not has_loader:
        host._engine_loader = None
    event = MagicMock()
    MainWindow.closeEvent(host, event)

    if has_loader:
        host._engine_loader.wait.assert_called_once_with(None)
    event.accept.assert_called_once_with()


def test_wait_without_a_limit_returns_once_the_load_has_ended(qapp) -> None:
    engine = GatedEngine("p1")
    loader = FilterEngineLoader(engine, DB, "p1")
    loader.start()
    threading.Timer(0.1, engine.gates["p1"].set).start()
    assert loader.wait(None)
    _pump(qapp, lambda: not loader._running)


def test_the_load_reports_and_quits_its_thread_on_any_thread(qapp) -> None:
    """The runnable outside a QThread of its own: it reports and still ends cleanly."""
    from workers.filter_engine_loader import _LoaderRunnable

    engine = GatedEngine("p1")
    engine.gates["p1"].set()
    worker = _LoaderRunnable(engine, DB, "p1", 1)
    built: list[tuple] = []
    worker.built.connect(lambda generation, ctx: built.append((generation, ctx)))
    runner = threading.Thread(target=worker.run)
    runner.start()
    runner.join(5)
    _pump(qapp, lambda: built == [(1, "snapshot-p1")])
