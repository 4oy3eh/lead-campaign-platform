#!/usr/bin/env python3
"""A background stats query may never touch the GUI thread's DB connection.

Regression (code audit, 2026-09-26): refresh_stats and refresh_dashboard
handed AsyncRunner a closure over the dashboard tab's StatsController, which
holds the GUI thread's psycopg2 connection. AsyncRunner runs it on a QThreadPool
thread, so two threads used one connection — and a failed stats query
rolls back on error by design, which on that connection can discard an
uncommitted GUI-thread transaction such as a campaign's company reservations.
WorkerBase's own docstring forbids exactly this.

Run:
    python -m pytest test/test_stats_off_thread.py -v
"""

import os
import sys
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest  # noqa: E402

pytest.importorskip("PyQt6.QtWidgets")

import ui.main_window as mw  # noqa: E402

SHARED_DB = SimpleNamespace(name="gui-thread-connection")


class _FakeOwn:
    """Stands in for the thread's own manager; records that it was closed."""

    def __init__(self, name):
        self.name = name
        self.disconnected = False

    def disconnect(self):
        self.disconnected = True


@pytest.fixture()
def window():
    """A MainWindow carrying only what _off_thread_stats reads."""
    win = mw.MainWindow.__new__(mw.MainWindow)
    win.db = SHARED_DB
    win.config = {"cfg": True}
    win.dashboard_tab = SimpleNamespace(
        stats_controller=SimpleNamespace(profile_name="firma1")
    )
    return win


@pytest.fixture()
def wired(monkeypatch):
    """Capture which db a controller was built on, and what was closed."""
    seen = {"controllers": [], "own": None}

    def fake_open(shared_db):
        assert shared_db is SHARED_DB
        own = _FakeOwn("thread-private-connection")
        seen["own"] = own
        return own

    def fake_controller(db, config, profile_name="default"):
        seen["controllers"].append((db, config, profile_name))
        return SimpleNamespace(tag=f"ctrl-on-{db.name}")

    monkeypatch.setattr(mw.WorkerBase, "open_own_db", staticmethod(fake_open))
    monkeypatch.setattr(mw, "StatsController", fake_controller)
    return seen


# ============================================================================
# The query runs on its own connection, and closes it
# ============================================================================


def test_the_controller_is_built_on_the_private_connection(window, wired):
    run = window._off_thread_stats(lambda ctrl: ctrl.tag)
    assert run() == "ctrl-on-thread-private-connection"

    db, config, profile_name = wired["controllers"][0]
    assert db is wired["own"]
    assert db is not SHARED_DB
    assert config == {"cfg": True}
    assert profile_name == "firma1"


def test_the_private_connection_is_closed_afterwards(window, wired):
    window._off_thread_stats(lambda ctrl: "done")()
    assert wired["own"].disconnected is True


def test_the_connection_is_closed_even_when_the_query_raises(window, wired):
    def boom(ctrl):
        raise RuntimeError("query failed")

    with pytest.raises(RuntimeError):
        window._off_thread_stats(boom)()
    assert wired["own"].disconnected is True


def test_the_profile_name_is_read_before_the_thread_starts(window, wired):
    """Read on the GUI thread, so a profile switch cannot race the query."""
    run = window._off_thread_stats(lambda ctrl: ctrl.tag)
    # The user switches profile after submit but before the thread runs.
    window.dashboard_tab.stats_controller.profile_name = "firma2"
    run()
    assert wired["controllers"][0][2] == "firma1"


# ============================================================================
# No private connection → no query at all
# ============================================================================


def test_no_private_connection_means_no_query(window, monkeypatch):
    """open_own_db raises instead of handing back the shared manager, so the
    refresh is skipped instead of running on the GUI connection."""

    def refuse(shared):
        raise mw.OwnConnectionError("refused")

    monkeypatch.setattr(mw.WorkerBase, "open_own_db", staticmethod(refuse))
    calls = []

    result = window._off_thread_stats(lambda ctrl: calls.append(ctrl))()

    assert result is None
    assert calls == []


def test_the_dashboard_slot_ignores_a_skipped_refresh(window):
    """A None result must not raise into the Qt slot or blank the cards."""
    applied = []
    window.dashboard_tab.apply_stats = lambda cross, single: applied.append((cross, single))
    mw.MainWindow._on_dashboard_fetched(window, None)
    assert applied == []


def test_the_dashboard_slot_applies_a_real_result(window):
    applied = []
    window.dashboard_tab.apply_stats = lambda cross, single: applied.append((cross, single))
    mw.MainWindow._on_dashboard_fetched(window, ({"a": 1}, {"b": 2}))
    assert applied == [({"a": 1}, {"b": 2})]
