#!/usr/bin/env python3
"""The app-wide follow-up brake: one switch that stops every follow-up send.

Switched off it must stop ALL of it - the scheduler offering a due follow-up,
MainWindow starting one, and the Send button - and it must consume nothing:
a scheduled follow-up whose window passes while the brake is on waits, it is
not written off as "missed". That last part is the whole point, because someone
switching this off is trying to stop mail going out, not to lose their queue.

Run:
    python -m pytest test/test_followup_brake.py -v
"""

import os
import sys
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest  # noqa: E402

QtWidgets = pytest.importorskip("PyQt6.QtWidgets")

from controllers.campaign_scheduler_service import CampaignSchedulerService  # noqa: E402

_APP = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])


class _Campaigns:
    """Just enough of ScheduledCampaignController to let a poll run."""

    def detect_missed_campaigns(self, *a, **k):
        return []

    def get_pending_and_running(self, *a, **k):
        return []

    def is_due_now(self, campaign):
        return False


class _Followups:
    """Records what the poll did to the follow-up queue, and in which order."""

    def __init__(self, due=(), missed=()):
        self._due = list(due)
        self._missed = list(missed)
        self.asked_due = 0
        self.asked_missed = 0
        self.held = 0
        self.order: list[str] = []

    def get_due(self):
        self.asked_due += 1
        self.order.append("due")
        return list(self._due)

    def detect_missed_followups(self, active_ids=None):
        self.asked_missed += 1
        self.order.append("missed")
        return list(self._missed)

    def hold_over_to_next_day(self):
        self.held += 1
        self.order.append("hold")
        # Held rows are dated tomorrow, so nothing is due or past any more.
        held_ids = [fu["id"] for fu in self._due]
        self._due = []
        return held_ids


def _service(enabled, due=(), missed=()):
    followups = _Followups(due=due, missed=missed)
    service = CampaignSchedulerService(
        _Campaigns(), followup_controller=followups,
        followups_enabled=lambda: enabled,
    )
    fired, missed_signal = [], []
    service.followup_due.connect(fired.append)
    service.followups_missed.connect(missed_signal.append)
    return service, followups, fired, missed_signal


# ---------------------------------------------------------------------------
# The scheduler: holding over, not skipping
# ---------------------------------------------------------------------------

def test_with_sending_on_a_due_followup_fires():
    service, followups, fired, _ = _service(True, due=[{"id": 7}])
    service._poll()

    assert fired == [7]
    assert followups.held == 0, "nothing is held while sending is on"


def test_with_the_brake_on_the_followup_is_held_over_instead_of_sent():
    service, followups, fired, _ = _service(False, due=[{"id": 7}])
    service._poll()

    assert fired == [], "it does not go out"
    assert followups.held == 1, "it is moved to tomorrow, at its own time"


def test_holding_happens_before_anything_can_call_it_missed():
    """Order is the whole point.

    Marking a date-passed follow-up "missed" is a state change too. If the hold
    ran after the missed check - or not at all - a queue held back over a
    weekend would be written off instead of waiting, which is the opposite of
    what someone switching sending off is asking for.
    """
    service, followups, fired, _ = _service(False, due=[{"id": 7}], missed=[{"id": 8}])
    service._poll()

    assert followups.order[0] == "hold", f"hold must come first, got {followups.order}"
    assert fired == []


def test_the_crash_cleanup_keeps_working_while_the_brake_is_on():
    """detect_missed_followups also files followups a crash left 'running'.

    That has nothing to do with the brake, so the block still runs - the hold
    simply leaves it nothing of its own to find.
    """
    service, followups, _, missed_signal = _service(False, missed=[{"id": 9}])
    service._poll()

    assert followups.asked_missed == 1
    assert missed_signal == [[{"id": 9}]]


def test_an_unreadable_switch_keeps_the_brake_on():
    """A broken provider must not release the brake by accident."""
    followups = _Followups(due=[{"id": 7}])

    def _broken():
        raise RuntimeError("config unreadable")

    service = CampaignSchedulerService(
        _Campaigns(), followup_controller=followups, followups_enabled=_broken,
    )
    fired = []
    service.followup_due.connect(fired.append)
    service._poll()

    assert fired == [] and followups.held == 1


def test_a_service_built_without_the_switch_sends_as_before():
    """Nothing else constructs it, but the default must not be a silent brake."""
    followups = _Followups(due=[{"id": 7}])
    service = CampaignSchedulerService(_Campaigns(), followup_controller=followups)
    fired = []
    service.followup_due.connect(fired.append)
    service._poll()

    assert fired == [7] and followups.held == 0


# ---------------------------------------------------------------------------
# What holding over actually does to a row
# ---------------------------------------------------------------------------

class _HoldDB:
    """Just enough of the DB for ScheduledFollowupController.hold_over_to_next_day."""

    def __init__(self, rows):
        self.rows = rows
        self.updates = []

    @property
    def followups(self):
        """This fake also plays the ``db.followups`` repository."""
        return self

    def get_scheduled_followups(self, statuses=None):
        return [dict(r) for r in self.rows]

    def update_scheduled_followup(self, followup_id, **fields):
        self.updates.append((followup_id, fields))
        for row in self.rows:
            if row["id"] == followup_id:
                row.update(fields)


def _controller(rows):
    from controllers.scheduled_followup_controller import ScheduledFollowupController

    db = _HoldDB(rows)
    return ScheduledFollowupController(db), db


def test_a_due_followup_moves_to_tomorrow_and_keeps_its_hour():
    """Its own hour is what stops it going out at night once sending resumes."""
    from datetime import date, timedelta

    today = date.today()
    rows = [{"id": 7, "status": "pending", "scheduled_date": today.isoformat(),
             "time_start": "10:00"}]
    ctrl, db = _controller(rows)

    assert ctrl.hold_over_to_next_day() == [7]
    assert db.updates == [
        (7, {"scheduled_date": (today + timedelta(days=1)).isoformat()}),
    ]
    assert rows[0]["time_start"] == "10:00", "the hour is never touched"
    assert rows[0]["status"] == "pending", "and it stays in the queue"


def test_a_followup_left_over_from_a_past_day_is_held_too_not_lost():
    """The app-was-closed case: it must not be written off as missed."""
    from datetime import date, timedelta

    rows = [{"id": 7, "status": "pending",
             "scheduled_date": (date.today() - timedelta(days=4)).isoformat(),
             "time_start": "09:30"}]
    ctrl, _ = _controller(rows)

    assert ctrl.hold_over_to_next_day() == [7]
    assert rows[0]["scheduled_date"] == (date.today() + timedelta(days=1)).isoformat()


def test_holding_twice_in_one_day_changes_nothing_the_second_time():
    """It runs on every 60 s poll, so it has to be idempotent within a day."""
    from datetime import date

    rows = [{"id": 7, "status": "pending", "scheduled_date": date.today().isoformat(),
             "time_start": "10:00"}]
    ctrl, db = _controller(rows)

    ctrl.hold_over_to_next_day()
    assert ctrl.hold_over_to_next_day() == [], "already tomorrow, nothing to do"
    assert len(db.updates) == 1


def test_a_followup_already_in_the_future_is_left_alone():
    from datetime import date, timedelta

    future = (date.today() + timedelta(days=3)).isoformat()
    rows = [{"id": 7, "status": "pending", "scheduled_date": future,
             "time_start": "10:00"}]
    ctrl, db = _controller(rows)

    assert ctrl.hold_over_to_next_day() == []
    assert db.updates == [] and rows[0]["scheduled_date"] == future


def test_a_whole_week_of_queue_is_held_together():
    """A pile held back for days must all survive, not just the newest."""
    from datetime import date, timedelta

    today = date.today()
    rows = [
        {"id": i, "status": "pending",
         "scheduled_date": (today - timedelta(days=i)).isoformat(),
         "time_start": "11:00"}
        for i in range(1, 8)
    ]
    ctrl, _ = _controller(rows)

    assert sorted(ctrl.hold_over_to_next_day()) == list(range(1, 8))
    tomorrow = (today + timedelta(days=1)).isoformat()
    assert {r["scheduled_date"] for r in rows} == {tomorrow}
    assert {r["time_start"] for r in rows} == {"11:00"}


# ---------------------------------------------------------------------------
# A released pile-up drains, it does not stampede
# ---------------------------------------------------------------------------

def test_only_one_followup_runs_at_a_time_app_wide():
    """Every profile sends through the same relay and reads the same mailbox.

    Per-profile serialisation was not enough: followups of different profiles
    running side by side still mean concurrent SMTP on one login and concurrent
    IMAP on one mailbox. And the day after the brake is released, a week of
    queue becomes due together - this is what drains it one at a time.
    """
    from ui.main_window import MainWindow

    calls = []
    host = SimpleNamespace(
        # Another profile's followup is already running.
        _followup_workers={99: SimpleNamespace(profile_id="other", profile_name="Other")},
        followup_ctrl=SimpleNamespace(
            get_by_id=lambda fid: {"id": fid, "campaign_id": None,
                                   "profile_id": "pid", "profile_name": "P"},
            mark_started=lambda fid: calls.append(("mark_started", fid)),
        ),
        _scheduler_service=SimpleNamespace(
            unregister_followup_running=lambda fid: calls.append(("unregister", fid)),
        ),
        followup_sending_enabled=lambda: True,
        _followup_reply_problem=lambda pid, name: None,
    )

    MainWindow._on_followup_due(host, 5)

    assert calls == [("unregister", 5)], "left pending, offered again next poll"


# ---------------------------------------------------------------------------
# MainWindow: the belt, and it must not consume the row
# ---------------------------------------------------------------------------

def test_a_due_followup_that_reaches_mainwindow_is_left_pending():
    from ui.main_window import MainWindow

    calls = []

    host = SimpleNamespace(
        _followup_workers={},
        followup_ctrl=SimpleNamespace(
            get_by_id=lambda fid: {"id": fid, "campaign_id": None,
                                   "profile_id": "pid", "profile_name": "P"},
            mark_started=lambda fid: calls.append(("mark_started", fid)),
            mark_failed=lambda fid, reason=None: calls.append(("mark_failed", fid)),
            cancel=lambda fid: calls.append(("cancel", fid)),
        ),
        _scheduler_service=SimpleNamespace(
            unregister_followup_running=lambda fid: calls.append(("unregister", fid)),
        ),
        followup_sending_enabled=lambda: False,
    )

    MainWindow._on_followup_due(host, 5)

    # Left pending: neither started nor failed nor cancelled, so it goes out
    # whole once the brake is released.
    assert calls == [("unregister", 5)]


def test_the_predicate_defaults_to_sending(make_config):
    """An older config.json without the key must behave as before."""
    from ui.main_window import MainWindow

    host = SimpleNamespace(config=make_config({}))
    assert MainWindow.followup_sending_enabled(host) is True


def test_the_predicate_reads_the_switch(make_config):
    from ui.main_window import MainWindow

    host = SimpleNamespace(config=make_config({"followup": {"sending_enabled": False}}))
    assert MainWindow.followup_sending_enabled(host) is False


# ---------------------------------------------------------------------------
# The switch itself
# ---------------------------------------------------------------------------

def test_the_switch_persists_the_moment_it_is_clicked(tmp_path, monkeypatch):
    """No Save button: a brake that waits for one is a brake you think is on."""
    import config_manager as cm
    import shared.paths as paths
    import ui.tabs.settings_tab as st

    monkeypatch.setattr(paths, "get_app_data_dir", lambda: tmp_path)
    config = cm.ConfigManager(config_file=str(tmp_path / "config.json"))
    assert config.settings.followup.sending_enabled is True

    tab = st.SettingsTab(config)
    try:
        tab.followup_send_checkbox.setChecked(False)
        assert config.settings.followup.sending_enabled is False
        # And it survives a restart, which is the only reason to persist at all.
        reloaded = cm.ConfigManager(config_file=str(tmp_path / "config.json"))
        assert reloaded.settings.followup.sending_enabled is False

        tab.followup_send_checkbox.setChecked(True)
        assert config.settings.followup.sending_enabled is True
    finally:
        tab.close()


def test_the_hint_says_out_loud_when_the_brake_is_on(tmp_path, monkeypatch):
    import config_manager as cm
    import shared.paths as paths
    import ui.tabs.settings_tab as st

    monkeypatch.setattr(paths, "get_app_data_dir", lambda: tmp_path)
    config = cm.ConfigManager(config_file=str(tmp_path / "config.json"))
    tab = st.SettingsTab(config)
    try:
        on_text = tab.followup_brake_hint.text()
        tab.followup_send_checkbox.setChecked(False)
        off_text = tab.followup_brake_hint.text()
    finally:
        tab.close()

    assert off_text != on_text
    assert "AUSGESCHALTET" in off_text or "is OFF" in off_text


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-v"]))
