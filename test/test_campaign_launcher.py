"""Tests for CampaignLauncher — async prep, per-profile queue, parallelism.

Uses a QCoreApplication with manual event pumping (no GUI). The orchestrator
is faked; the CampaignRegistry is real, so session bookkeeping and the
``session_removed``-driven queue drain are exercised for real.
"""
from __future__ import annotations

import threading
import time
from types import SimpleNamespace

import pytest
from PyQt6.QtCore import QCoreApplication

from controllers.campaign_launcher import CampaignLauncher
from controllers.campaign_registry import CampaignRegistry, CampaignSession


@pytest.fixture(scope="module")
def qapp():
    app = QCoreApplication.instance() or QCoreApplication([])
    yield app


def _pump(qapp, condition, timeout: float = 5.0) -> None:
    """Process events until *condition()* or timeout."""
    deadline = time.monotonic() + timeout
    while not condition():
        qapp.processEvents()
        if time.monotonic() > deadline:
            raise TimeoutError("condition not met while pumping events")
        time.sleep(0.005)


class FakeOrchestrator:
    """Records calls; prep runs in the launcher's background thread."""

    def __init__(self, prep_delay: float = 0.05, fail_profiles: set | None = None):
        self.prep_delay = prep_delay
        self.fail_profiles = fail_profiles or set()
        self.prepared_for: list[str] = []
        self.launched: list[tuple] = []      # (profile_id, n_prepared, sc_id)
        self.prep_threads: list[int] = []
        self.launch_threads: list[int] = []
        self.registry: CampaignRegistry | None = None

    def prepare_email_content(self, run_config, companies):
        self.prep_threads.append(threading.get_ident())
        time.sleep(self.prep_delay)
        if run_config.profile_id in self.fail_profiles:
            raise RuntimeError("template explosion")
        self.prepared_for.append(run_config.profile_id)
        return [dict(c, prepared=True) for c in companies]

    def launch_email_prepared(self, run_config, prepared, sc_id=None):
        self.launch_threads.append(threading.get_ident())
        self.launched.append((run_config.profile_id, len(prepared), sc_id))
        # Real orchestrator registers a session here — mimic that.
        self.registry.add_session(CampaignSession(
            profile_id=run_config.profile_id,
            profile_name=run_config.profile_name,
            campaign_type="email",
            worker=object(),
        ))


def _rc(pid: str) -> SimpleNamespace:
    return SimpleNamespace(profile_id=pid, profile_name=f"Firma {pid}")


@pytest.fixture()
def env(qapp):
    registry = CampaignRegistry()
    orch = FakeOrchestrator()
    orch.registry = registry
    launcher = CampaignLauncher(orch, registry)
    return SimpleNamespace(qapp=qapp, registry=registry, orch=orch, launcher=launcher)


COMPANIES = [{"company_id": i} for i in range(1, 6)]


class TestLaunch:
    def test_async_launch_and_busy_window(self, env):
        started = []
        env.launcher.email_started.connect(lambda p, s: started.append((p, s)))

        assert env.launcher.launch_email(_rc("A"), COMPANIES) is True
        # Busy immediately (prep in flight), before any session exists.
        assert env.launcher.is_profile_busy("A")
        assert not env.registry.is_profile_running("A")

        _pump(env.qapp, lambda: started)
        assert started == [("A", None)]
        assert env.orch.launched == [("A", len(COMPANIES), None)]
        # Session registered → still busy, now via the registry.
        assert env.registry.is_profile_running("A")
        # Prep ran off the GUI thread; worker start ran ON the GUI thread.
        gui = threading.get_ident()
        assert env.orch.prep_threads[0] != gui
        assert env.orch.launch_threads[0] == gui

    def test_two_profiles_run_in_parallel(self, env):
        """The core requirement: two firms' campaigns active at once."""
        started = []
        env.launcher.email_started.connect(lambda p, s: started.append(p))

        assert env.launcher.launch_email(_rc("A"), COMPANIES) is True
        assert env.launcher.launch_email(_rc("B"), COMPANIES) is True

        _pump(env.qapp, lambda: len(started) == 2)
        assert sorted(started) == ["A", "B"]
        assert env.registry.is_profile_running("A")
        assert env.registry.is_profile_running("B")
        assert len(env.registry.get_all_sessions()) == 2

    def test_busy_profile_rejected(self, env):
        env.launcher.launch_email(_rc("A"), COMPANIES)
        assert env.launcher.launch_email(_rc("A"), COMPANIES) is False
        _pump(env.qapp, lambda: env.registry.is_profile_running("A"))
        assert env.launcher.launch_email(_rc("A"), COMPANIES) is False
        assert len(env.orch.launched) == 1

    def test_prep_failure_frees_profile(self, env):
        env.orch.fail_profiles = {"A"}
        failed = []
        env.launcher.email_failed.connect(lambda p, s, e: failed.append((p, s, e)))

        assert env.launcher.launch_email(_rc("A"), COMPANIES, scheduled_campaign_id=77)
        _pump(env.qapp, lambda: failed)
        pid, sc_id, err = failed[0]
        assert (pid, sc_id) == ("A", 77)
        assert "template explosion" in err
        assert env.orch.launched == []
        assert not env.launcher.is_profile_busy("A")


class TestQueue:
    def test_queued_campaign_fires_on_session_end(self, env):
        ready = []
        env.launcher.scheduled_ready.connect(ready.append)

        env.launcher.launch_email(_rc("A"), COMPANIES)
        _pump(env.qapp, lambda: env.registry.is_profile_running("A"))

        env.launcher.queue_scheduled("A", 101)
        env.launcher.queue_scheduled("A", 102)
        env.launcher.queue_scheduled("A", 101)  # dedup
        assert env.launcher.queued_campaign_ids() == [101, 102]
        assert not ready

        env.registry.remove_session("A")  # campaign finished
        assert ready == [101]             # FIFO, one per free event
        assert env.launcher.queued_campaign_ids() == [102]

        # Next session cycle drains the rest.
        env.registry.add_session(CampaignSession(
            profile_id="A", profile_name="Firma A",
            campaign_type="email", worker=object(),
        ))
        env.registry.remove_session("A")
        assert ready == [101, 102]
        assert env.launcher.queued_campaign_ids() == []

    def test_drop_queued(self, env):
        env.launcher.queue_scheduled("A", 5)
        env.launcher.queue_scheduled("B", 6)
        env.launcher.drop_queued(5)
        assert env.launcher.queued_campaign_ids() == [6]

    def test_queue_changed_signal(self, env):
        """UI hook: fires on enqueue, drop, and dequeue — not on duplicates."""
        changes = []
        env.launcher.queue_changed.connect(lambda: changes.append(1))

        env.launcher.queue_scheduled("A", 1)   # +1
        env.launcher.queue_scheduled("A", 1)   # dedup → no signal
        env.launcher.queue_scheduled("A", 2)   # +1
        env.launcher.drop_queued(99)           # not queued → no signal
        env.launcher.drop_queued(2)            # +1
        assert len(changes) == 3

        env.registry.add_session(CampaignSession(
            profile_id="A", profile_name="Firma A",
            campaign_type="email", worker=object(),
        ))
        env.registry.remove_session("A")       # dequeue #1 → +1
        assert len(changes) == 4
        assert env.launcher.queued_campaign_ids() == []

    def test_other_profiles_queue_untouched(self, env):
        ready = []
        env.launcher.scheduled_ready.connect(ready.append)
        env.launcher.queue_scheduled("B", 7)

        env.launcher.launch_email(_rc("A"), COMPANIES)
        _pump(env.qapp, lambda: env.registry.is_profile_running("A"))
        env.registry.remove_session("A")
        assert ready == []  # B's queue must not fire on A's session end
        assert env.launcher.queued_campaign_ids() == [7]
