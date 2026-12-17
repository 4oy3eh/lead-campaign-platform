"""One guard over one SES account, whichever profile is sending."""

from __future__ import annotations

import os
import sys
import threading
import time
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import pytest  # noqa: E402
from PyQt6.QtWidgets import QApplication  # noqa: E402

from controllers import ses_account_guard as guard_module  # noqa: E402
from controllers.ses_account_guard import GuardLimits, SesAccountGuard  # noqa: E402
from shared.ses_sender import AccountState  # noqa: E402
from ui.main_window import MainWindow  # noqa: E402
from workers.email_worker import EmailWorker  # noqa: E402

_APP = QApplication.instance() or QApplication([])


def _state(enforcement="HEALTHY", enabled=True, max_24h=50000.0, sent=0.0):
    return AccountState(enforcement, enabled, max_24h, sent, 14.0)


class _Harness:
    """A guard whose account read is synchronous and counted."""

    def __init__(self, state=None, pending=0, limits=None):
        self.state = state or _state()
        self.pending = pending
        self.reads = 0
        self.passes = 0
        self.stops: list = []
        self.short: list = []
        self.guard = SesAccountGuard(
            read_state=self._read,
            pending_recipients=lambda: self.pending,
            start_bounce_pass=self._bounce_pass,
            limits=limits or GuardLimits(),
        )
        self.guard._runner = SimpleNamespace(
            run=lambda fn: self.guard._on_state(fn())
        )
        self.guard.stop_required.connect(lambda *a: self.stops.append(a))
        self.guard.quota_short.connect(lambda *a: self.short.append(a))

    def _read(self):
        self.reads += 1
        return self.state

    def _bounce_pass(self):
        self.passes += 1

    def tick(self):
        self.guard._tick()

    def send(self, count):
        for _ in range(count):
            self.guard.note_sent()


@pytest.fixture
def harness():
    created: list = []

    def build(**kwargs) -> _Harness:
        built = _Harness(**kwargs)
        built.guard.set_active(True)
        created.append(built)
        return built

    yield build
    for built in created:
        built.guard.set_active(False)


# ============================================================================
# The account
# ============================================================================


def test_a_healthy_account_stops_nothing(harness):
    run = harness()
    assert run.stops == []
    assert run.guard.stopped is False


def test_starting_looks_at_once(harness):
    """A campaign must not run five minutes into a paused account."""
    run = harness()
    assert (run.reads, run.passes) == (1, 1)


def test_one_read_per_tick_however_many_campaigns(harness):
    """A second campaign starting changes nothing: the guard is one."""
    run = harness()
    run.guard.set_active(True)
    run.tick()
    assert run.reads == 2


def test_a_pause_by_aws_is_a_hard_stop(harness):
    run = harness(state=_state("SHUTDOWN"))
    assert run.stops == [(guard_module.STOP_PAUSED, "SHUTDOWN", False)]


def test_a_console_switch_is_a_hard_stop(harness):
    run = harness(state=_state(enabled=False))
    assert run.stops[0][0] == guard_module.STOP_PAUSED


def test_a_review_stops_but_can_be_overridden(harness):
    run = harness(state=_state("PROBATION"))
    assert run.stops == [(guard_module.STOP_REVIEW, "PROBATION", True)]


def test_an_unknown_status_is_treated_as_a_review(harness):
    """AWS may add values; the safe reading is to ask."""
    run = harness(state=_state("SOMETHING_NEW"))
    assert run.stops[0][0] == guard_module.STOP_REVIEW


def test_an_accepted_review_does_not_ask_again(harness):
    run = harness(state=_state("PROBATION"))
    run.guard.release()
    run.tick()
    assert len(run.stops) == 1
    assert run.guard.stopped is False


def test_a_stop_is_raised_once(harness):
    run = harness(state=_state("SHUTDOWN"))
    run.tick()
    assert len(run.stops) == 1


def test_a_lifted_stop_clears_by_itself(harness):
    run = harness(state=_state("SHUTDOWN"))
    run.state = _state()
    run.tick()
    assert run.guard.stopped is False


def test_a_used_up_quota_is_a_hard_stop(harness):
    run = harness(state=_state(max_24h=1000, sent=1000))
    assert run.stops[0][0] == guard_module.STOP_QUOTA
    assert run.stops[0][2] is False


def test_an_unlimited_quota_never_stops(harness):
    run = harness(state=_state(max_24h=-1, sent=1_000_000), pending=10**6)
    assert run.stops == []
    assert run.short == []


def test_a_failed_read_says_nothing_about_the_account(harness):
    run = harness()
    run.guard._on_state(None)
    assert run.stops == []


def test_a_queue_above_the_quota_warns_once(harness):
    run = harness(state=_state(max_24h=1000, sent=900), pending=500)
    run.tick()
    assert run.short == [(100, 500)]
    assert run.stops == []


def test_nothing_is_read_when_sending_is_over(harness):
    run = harness()
    run.guard.set_active(False)
    assert run.guard._timer.isActive() is False


# ============================================================================
# The bounces
# ============================================================================


def test_bounces_stop_at_the_share(harness):
    run = harness()
    run.send(100)
    run.guard.note_bounced(4)
    assert run.stops == [(guard_module.STOP_BOUNCES, "4/100", True)]


def test_below_the_share_nothing_happens(harness):
    run = harness()
    run.send(100)
    run.guard.note_bounced(3)
    assert run.stops == []


def test_a_handful_of_test_mails_stops_nothing(harness):
    """One bounce in five is 20 % and says nothing about a list."""
    run = harness()
    run.send(5)
    run.guard.note_bounced(1)
    assert run.stops == []


def test_bounces_from_every_profile_add_up(harness):
    run = harness()
    run.send(100)
    run.guard.note_bounced(2)
    run.guard.note_bounced(2)
    assert len(run.stops) == 1


def test_the_limits_come_from_the_caller(harness):
    run = harness(limits=GuardLimits(bounce_percent=10, min_sent=10))
    run.send(10)
    run.guard.note_bounced(1)
    assert run.stops[0][0] == guard_module.STOP_BOUNCES


def test_going_on_restarts_the_count(harness):
    run = harness()
    run.send(100)
    run.guard.note_bounced(10)
    run.guard.release()
    run.send(100)
    run.guard.note_bounced(1)
    assert len(run.stops) == 1


def test_a_finished_stretch_does_not_weigh_on_the_next():
    run = _Harness()
    run.guard.set_active(True)
    run.send(100)
    run.guard.note_bounced(3)
    run.guard.set_active(False)
    run.guard.set_active(True)
    run.send(100)
    run.guard.note_bounced(3)
    assert run.stops == []
    run.guard.set_active(False)


def test_bounces_outside_a_campaign_are_not_counted():
    run = _Harness()
    run.guard.note_bounced(50)
    run.guard.set_active(True)
    run.send(100)
    run.guard.note_bounced(1)
    assert run.stops == []
    run.guard.set_active(False)


# ============================================================================
# Boundaries (found by mutation testing, docs/mutation_2026-12.md)
# ============================================================================


def test_a_share_just_below_the_limit_does_not_stop(harness):
    """4 of 101 is 3.96 %: under the 4 % that stops."""
    run = harness()
    run.send(101)
    run.guard.note_bounced(4)
    assert run.stops == []


def test_a_pass_that_found_no_bounce_decides_nothing(harness):
    """Early bounces are judged when the next bounce arrives, not on an empty pass."""
    run = harness()
    run.send(10)
    run.guard.note_bounced(5)
    run.send(40)
    run.guard.note_bounced(0)
    assert run.stops == []


def test_after_going_on_the_sends_count_from_nothing(harness):
    """Going on needs ``min_sent`` new sends before bounces can stop again."""
    run = harness()
    run.send(100)
    run.guard.note_bounced(10)
    run.guard.release()
    run.send(49)
    run.guard.note_bounced(10)
    assert len(run.stops) == 1


def test_after_going_on_the_bounces_count_from_nothing(harness):
    run = harness()
    run.send(100)
    run.guard.note_bounced(10)
    run.guard.release()
    run.send(100)
    run.guard.note_bounced(3)
    assert len(run.stops) == 1


def test_a_stop_ends_with_the_sending(harness):
    run = harness()
    run.send(100)
    run.guard.note_bounced(10)
    run.guard.set_active(False)
    assert run.guard.stopped is False


def test_the_next_stretch_needs_its_own_sends(harness):
    run = harness()
    run.guard.set_active(False)
    run.guard.set_active(True)
    run.send(49)
    run.guard.note_bounced(10)
    assert run.stops == []


def test_an_accepted_review_is_asked_again_in_the_next_stretch(harness):
    run = harness(state=_state("PROBATION"))
    run.guard.release()
    run.guard.set_active(False)
    run.guard.set_active(True)
    assert [stop[0] for stop in run.stops] == [guard_module.STOP_REVIEW] * 2


def test_the_quota_warning_comes_again_in_the_next_stretch(harness):
    run = harness(state=_state(max_24h=1000, sent=900), pending=500)
    run.guard.set_active(False)
    run.guard.set_active(True)
    assert run.short == [(100, 500), (100, 500)]


def test_a_queue_that_fits_the_quota_exactly_does_not_warn(harness):
    run = harness(state=_state(max_24h=1000, sent=900), pending=100)
    assert run.short == []


def test_an_absent_status_is_healthy(harness):
    """``EnforcementStatus`` missing from GetAccount reads as an empty status."""
    run = harness(state=_state(""))
    assert run.stops == []


# ============================================================================
# Stopping everybody (MainWindow's half)
# ============================================================================


class _Worker:
    def __init__(self):
        self.paused = False

    def pause(self):
        self.paused = True

    def resume(self):
        self.paused = False


def _session(pid, kind="email", paused=False, total=0, current=0):
    return SimpleNamespace(
        profile_id=pid, campaign_type=kind, worker=_Worker(), is_paused=paused,
        total=total, current=current,
    )


class _Registry:
    def __init__(self, sessions):
        self.sessions = {s.profile_id: s for s in sessions}

    def get_all_sessions(self):
        return list(self.sessions.values())

    def get_session(self, pid):
        return self.sessions.get(pid)

    def update_session(self, pid, **fields):
        self.sessions[pid].__dict__.update(fields)


class _Host(SimpleNamespace):
    _mail_sessions = MainWindow._mail_sessions
    _pause_for_guard = MainWindow._pause_for_guard
    _continue_after_ses_guard = MainWindow._continue_after_ses_guard
    _on_mail_session_added = MainWindow._on_mail_session_added
    _pending_recipients = MainWindow._pending_recipients
    _sync_ses_guard = MainWindow._sync_ses_guard


def _host(sessions, stopped=False, backend="ses_api"):
    calls = SimpleNamespace(active=[], released=0)

    def release():
        calls.released += 1

    return _Host(
        campaign_registry=_Registry(sessions),
        _ses_guard_paused=set(),
        smtp_config={"backend": backend},
        ses_guard=SimpleNamespace(
            stopped=stopped, set_active=calls.active.append, release=release
        ),
        calls=calls,
    )


def test_every_mail_session_of_every_profile_pauses():
    sessions = [_session("a"), _session("b", "followup")]
    host = _host(sessions)

    for session in host._mail_sessions():
        host._pause_for_guard(session)

    assert all(s.worker.paused for s in sessions)
    assert all(s.is_paused for s in sessions)


def test_a_contact_form_run_is_not_a_mail_session():
    """It does not go through SES at all."""
    forms = _session("a", "forms_send")
    host = _host([forms])

    assert host._mail_sessions() == []
    host._pause_for_guard(forms)
    assert forms.worker.paused is False


def test_a_session_starting_during_a_stop_waits():
    """The one path every start takes, a scheduled campaign included."""
    late = _session("a")
    host = _host([late], stopped=True)

    host._on_mail_session_added("a")

    assert late.worker.paused is True


def test_going_on_resumes_only_what_the_guard_paused():
    by_guard = _session("a")
    by_hand = _session("b", paused=True)
    by_hand.worker.paused = True
    host = _host([by_guard, by_hand])

    host._pause_for_guard(by_guard)
    host._pause_for_guard(by_hand)
    host._continue_after_ses_guard()

    assert by_guard.worker.paused is False
    assert by_hand.worker.paused is True
    assert host.calls.released == 1


def test_the_guard_only_runs_over_ses():
    host = _host([_session("a")], backend="smtp")
    host._sync_ses_guard()
    assert host.calls.active == [False]


def test_the_guard_runs_while_mail_goes_out_over_ses():
    host = _host([_session("a")])
    host._sync_ses_guard()
    assert host.calls.active == [True]


def test_pending_recipients_cover_every_session_and_the_copies():
    host = _host([_session("a", total=100, current=50), _session("b", total=10)])
    # 50 left of 100 with all copies pending pro rata, plus 10 + 10.
    assert host._pending_recipients() == 120


# ============================================================================
# Contact forms
# ============================================================================


def _form_worker():
    worker = SimpleNamespace(
        _running=True,
        _form_threads=[],
        _form_slots=threading.BoundedSemaphore(2),
    )
    worker._send_form_in_slot = lambda company: EmailWorker._send_form_in_slot(
        worker, company
    )
    return worker


def test_forms_never_outrun_their_slots():
    worker = _form_worker()
    release = threading.Event()
    running: list = []
    peak: list = []

    def submit(_company):
        running.append(1)
        peak.append(len(running))
        release.wait(5)
        running.pop()

    worker._send_form_for_company = submit
    launcher = threading.Thread(
        target=lambda: [
            EmailWorker._launch_form_thread(worker, {"company_id": n}) for n in range(4)
        ]
    )
    launcher.start()
    time.sleep(0.3)
    assert len(running) == 2
    assert launcher.is_alive(), "the mail loop should be waiting for a slot"

    release.set()
    launcher.join(5)
    for thread in worker._form_threads:
        thread.join(5)
    assert max(peak) == 2


def test_a_failed_form_gives_its_slot_back():
    worker = _form_worker()

    def boom(_company):
        raise ValueError("no form")

    worker._send_form_for_company = boom
    worker._form_slots.acquire()
    worker._form_slots.acquire()

    with pytest.raises(ValueError):
        EmailWorker._send_form_in_slot(worker, {})

    assert worker._form_slots.acquire(blocking=False) is True


def test_stop_does_not_wait_for_a_slot():
    worker = _form_worker()
    worker._form_slots.acquire()
    worker._form_slots.acquire()
    worker._running = False

    EmailWorker._launch_form_thread(worker, {"company_id": 1})

    assert worker._form_threads == []
