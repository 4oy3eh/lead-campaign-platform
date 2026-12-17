"""``SentHistoryRefresher``: the filter engine's sent history, re-read off the GUI thread.

The read runs on a pool thread with a connection of its own; the result is
applied on the GUI thread. Until the newest request is applied, actions that
select companies by the filter (Load) wait, so none of them sees the history
from before the send. A runner stand-in hands results back in any order.
"""

from __future__ import annotations

from collections.abc import Callable
from types import SimpleNamespace

import pytest
from PyQt6.QtCore import QObject, pyqtSignal

from workers import sent_history_refresher as module
from workers.sent_history_refresher import SentHistoryRefresher
from workers.worker_base import OwnConnectionError, WorkerBase

SHARED = SimpleNamespace(config={"host": "gui-thread"})


class ManualRunner(QObject):
    """Holds submitted reads; the test runs them in the order it chooses."""

    result = pyqtSignal(object)

    def __init__(self) -> None:
        """Start with nothing submitted."""
        super().__init__()
        self.jobs: list[Callable[[], object]] = []

    def run(self, fn: Callable[[], object]) -> None:
        """Keep *fn* for later.

        Args:
            fn: The read to run.
        """
        self.jobs.append(fn)

    def finish(self, index: int = 0) -> None:
        """Run one held read on this thread and deliver its result.

        Args:
            index: Which held read.
        """
        self.result.emit(self.jobs.pop(index)())


class FakeEngine:
    """Records reads and applies; ``stale`` makes the next applies refuse."""

    def __init__(self) -> None:
        """Nothing read yet."""
        self.reads: list[object] = []
        self.applied: list[object] = []
        self.stale = 0

    def read_sent_history(self, db: object) -> object:
        self.reads.append(db)
        return f"history-{len(self.reads)}"

    def apply_sent_history(self, history: object) -> bool:
        if self.stale:
            self.stale -= 1
            return False
        self.applied.append(history)
        return True


class OwnDB:
    """The pool thread's own connection."""

    def __init__(self) -> None:
        """Open."""
        self.disconnected = False

    def disconnect(self) -> None:
        """Remember the close."""
        self.disconnected = True


@pytest.fixture()
def own(monkeypatch: pytest.MonkeyPatch) -> list[OwnDB]:
    """Every read opens a fresh own connection from SHARED; returns them all."""
    opened: list[OwnDB] = []

    def open_own(db: object) -> OwnDB:
        assert db is SHARED
        opened.append(OwnDB())
        return opened[-1]

    monkeypatch.setattr(WorkerBase, "open_own_db", staticmethod(open_own))
    return opened


@pytest.fixture()
def wired(own: list[OwnDB]) -> SimpleNamespace:
    """A refresher on a fake engine and a manual runner; signals recorded."""
    engine, runner = FakeEngine(), ManualRunner()
    refresher = SentHistoryRefresher(engine, lambda: SHARED, runner=runner)
    seen = SimpleNamespace(engine=engine, runner=runner, refresher=refresher, own=own,
                           applied=0, failed=[])

    def count_applied() -> None:
        seen.applied += 1

    refresher.applied.connect(count_applied)
    refresher.failed.connect(seen.failed.append)
    seen.idle = 0

    def count_idle() -> None:
        seen.idle += 1

    refresher.idle.connect(count_idle)
    return seen


def test_the_read_runs_on_its_own_connection_and_is_applied(wired) -> None:
    wired.refresher.request()
    assert wired.engine.reads == []  # nothing on the calling (GUI) thread
    assert wired.refresher.is_pending()

    wired.runner.finish()

    assert wired.engine.reads == [wired.own[0]]
    assert wired.own[0].disconnected
    assert wired.engine.applied == ["history-1"]
    assert wired.applied == 1
    assert not wired.refresher.is_pending()


def test_a_load_waits_until_the_history_is_applied(wired) -> None:
    ran: list[str] = []
    wired.refresher.request()

    assert wired.refresher.when_fresh("email_load", lambda: ran.append("load")) is True
    assert ran == []
    wired.runner.finish()
    assert ran == ["load"]


def test_without_a_pending_read_the_load_runs_at_once(wired) -> None:
    assert wired.refresher.when_fresh("email_load", lambda: None) is False


def test_an_older_result_arriving_last_is_ignored(wired) -> None:
    """Two sends in a row: only the newest read counts, whatever the order."""
    ran: list[str] = []
    wired.refresher.request()
    wired.refresher.request()
    wired.refresher.when_fresh("email_load", lambda: ran.append("load"))

    wired.runner.finish(1)  # the newer read
    assert wired.engine.applied == ["history-1"]
    assert ran == ["load"]
    wired.runner.finish(0)  # the older read, late
    assert wired.engine.applied == ["history-1"]
    assert wired.applied == 1


def test_an_older_result_does_not_release_the_wait(wired) -> None:
    ran: list[str] = []
    wired.refresher.request()
    wired.refresher.request()
    wired.refresher.when_fresh("email_load", lambda: ran.append("load"))

    wired.runner.finish(0)  # the older read first
    assert ran == [] and wired.refresher.is_pending()
    wired.runner.finish(0)
    assert ran == ["load"]


def test_a_result_for_a_reloaded_engine_is_read_again(wired) -> None:
    """The engine reloaded its companies meanwhile: read against the new snapshot."""
    ran: list[str] = []
    wired.engine.stale = 1
    wired.refresher.request()
    wired.refresher.when_fresh("email_load", lambda: ran.append("load"))

    wired.runner.finish()
    assert wired.engine.applied == [] and ran == []
    assert len(wired.runner.jobs) == 1  # read again
    wired.runner.finish()
    assert wired.engine.applied == ["history-2"]
    assert ran == ["load"]


def test_a_failed_read_keeps_the_wait_and_reports(wired, monkeypatch) -> None:
    """The owner reloads the whole engine and releases the wait afterwards."""
    ran: list[str] = []

    def refuse(_db: object) -> object:
        raise OwnConnectionError("connection refused")

    monkeypatch.setattr(WorkerBase, "open_own_db", staticmethod(refuse))
    wired.refresher.request()
    wired.refresher.when_fresh("email_load", lambda: ran.append("load"))
    wired.runner.finish()

    assert wired.failed == ["connection refused"]
    assert wired.engine.applied == [] and ran == []
    assert wired.refresher.is_pending()
    wired.refresher.release()
    assert ran == ["load"] and not wired.refresher.is_pending()


def test_the_connection_is_closed_when_the_read_fails(wired, monkeypatch) -> None:
    def broken(_db: object) -> object:
        raise RuntimeError("relation does not exist")

    monkeypatch.setattr(wired.engine, "read_sent_history", broken)
    wired.refresher.request()
    wired.runner.finish()

    assert wired.own[0].disconnected
    assert wired.failed == ["relation does not exist"]


def test_nothing_to_read_before_the_engine_loaded(wired, monkeypatch) -> None:
    """No snapshot yet: the full load brings the history; nothing waits."""
    monkeypatch.setattr(wired.engine, "read_sent_history", lambda _db: None)
    ran: list[str] = []
    wired.refresher.request()
    wired.refresher.when_fresh("email_load", lambda: ran.append("load"))
    wired.runner.finish()

    assert ran == ["load"] and wired.applied == 0
    assert not wired.refresher.is_pending()
    assert wired.idle == 1  # the busy bar goes although nothing was applied


def test_requests_are_counted(wired) -> None:
    """The owner compares the count to see whether a full load predates a send."""
    assert wired.refresher.requests == 0
    wired.refresher.request()
    wired.refresher.request()
    assert wired.refresher.requests == 2


def test_the_module_reads_through_the_engine(own) -> None:
    engine = FakeEngine()
    assert module.read_sent_history(engine, SHARED) == "history-1"
    assert own[0].disconnected


def test_a_read_again_after_a_reconnect_uses_the_new_database(monkeypatch) -> None:
    """The stale result of the old database is read again from the new one."""
    sources: list[object] = []

    def open_own(db: object) -> OwnDB:
        sources.append(db)
        return OwnDB()

    monkeypatch.setattr(WorkerBase, "open_own_db", staticmethod(open_own))
    databases = {"now": "old-db"}
    engine, runner = FakeEngine(), ManualRunner()
    engine.stale = 1
    refresher = SentHistoryRefresher(engine, lambda: databases["now"], runner=runner)

    refresher.request()
    databases["now"] = "new-db"  # Settings: save and reconnect
    runner.finish()
    runner.finish()

    assert sources == ["old-db", "new-db"]
    assert engine.applied == ["history-2"]


def test_a_raising_held_action_does_not_drop_the_others(wired, caplog) -> None:
    """Each held action runs; a failing one is logged; idle still comes."""
    ran: list[str] = []

    def broken() -> None:
        raise RuntimeError("load broke")

    wired.refresher.request()
    wired.refresher.when_fresh("email_load", broken)
    wired.refresher.when_fresh("review_groups", lambda: ran.append("review"))
    with caplog.at_level("ERROR"):
        wired.runner.finish()

    assert ran == ["review"]
    assert "load broke" in caplog.text
    assert wired.idle == 1 and not wired.refresher.is_pending()


def test_held_actions_run_once_per_kind_and_the_last_load_click_wins(wired) -> None:
    """Three Load clicks while waiting load once, with the last filters."""
    ran: list[str] = []
    wired.refresher.request()
    for limit in (10, 20, 30):
        wired.refresher.when_fresh("email_load", lambda n=limit: ran.append(f"load {n}"))
    wired.refresher.when_fresh("discovery", lambda: ran.append("discovery"))
    wired.refresher.when_fresh("discovery", lambda: ran.append("discovery"))
    wired.refresher.when_fresh("review_groups", lambda: ran.append("review"))
    wired.refresher.when_fresh("review_groups", lambda: ran.append("review"))

    wired.runner.finish()

    assert ran == ["load 30", "discovery", "review"]
