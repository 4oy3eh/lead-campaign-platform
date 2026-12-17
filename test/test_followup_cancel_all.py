#!/usr/bin/env python3
"""Deleting every scheduled follow-up at once, and the Scheduled tab's views.

Asked for because the reply matching cannot be trusted yet: nobody can say
which firms already answered, so nothing scheduled may go out. The button sits
next to the follow-up brake in Settings > Replies, asks first, and cancels
only what is still 'pending' - history (completed / missed / failed) stays,
and a follow-up running right now is not touched.

The Scheduled tab got a View filter to match: "Active" is what is still going
to run or is running, "Scheduled follow-ups" is exactly what that button
deletes, and rows whose moment passed (missed / timed out / failed) have a view
of their own instead of crowding "Active".

Run:
    python -m pytest test/test_followup_cancel_all.py -v
"""

import os
import sys
from pathlib import Path
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest  # noqa: E402

QtWidgets = pytest.importorskip("PyQt6.QtWidgets")

_APP = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])


# ---------------------------------------------------------------------------
# Controller
# ---------------------------------------------------------------------------

def test_the_controller_cancels_through_one_db_call():
    from controllers.scheduled_followup_controller import ScheduledFollowupController

    calls = []
    db = SimpleNamespace(followups=SimpleNamespace(
        cancel_pending_scheduled_followups=lambda: calls.append("bulk") or [3, 7],
    ))
    assert ScheduledFollowupController(db).cancel_all_pending() == [3, 7]
    assert calls == ["bulk"], "one conditional UPDATE, not a read-then-write loop"


# ---------------------------------------------------------------------------
# PostgreSQL: only 'pending' rows change
# ---------------------------------------------------------------------------

@pytest.fixture()
def pg_db(pg_database):
    """A connected manager on a throwaway database with the scheduled tables."""
    from database.connection import Database
    from test.revision_ddl import create

    manager = Database(pg_database())
    assert manager.connect(quiet=True)
    # The scheduled tables reference companies; only the key is needed.
    cur = manager.conn.cursor()
    cur.execute("CREATE TABLE companies (id SERIAL PRIMARY KEY)")
    manager.conn.commit()
    cur.close()
    create(manager.conn, "SCHEDULED_DDL")
    yield manager
    manager.conn.close()


def test_pg_cancels_pending_and_leaves_every_other_status(pg_db):
    ids = {}
    for status in ("pending", "pending", "running", "completed", "missed",
                   "failed", "cancelled"):
        fid = pg_db.followups.create_scheduled_followup(
            campaign_id=None, profile_id="pid", profile_name="P",
            scheduled_date="2026-10-20", time_start="09:00",
        )
        pg_db.followups.update_scheduled_followup(fid, status=status)
        ids.setdefault(status, []).append(fid)

    assert pg_db.followups.cancel_pending_scheduled_followups() == sorted(ids["pending"])

    after = {fu["id"]: fu["status"] for fu in pg_db.followups.get_scheduled_followups()}
    for fid in ids["pending"]:
        assert after[fid] == "cancelled"
    for status in ("running", "completed", "missed", "failed", "cancelled"):
        assert after[ids[status][0]] == status, f"{status} must stay {status}"

    assert pg_db.followups.cancel_pending_scheduled_followups() == [], "nothing left the second time"


# ---------------------------------------------------------------------------
# Settings: the button only asks
# ---------------------------------------------------------------------------

def test_the_button_sits_with_the_brake_and_only_emits(tmp_path, monkeypatch):
    import config_manager as cm
    import shared.paths as paths
    import ui.tabs.settings_tab as st

    monkeypatch.setattr(paths, "get_app_data_dir", lambda: tmp_path)
    config = cm.ConfigManager(config_file=str(tmp_path / "config.json"))
    tab = st.SettingsTab(config)
    try:
        fired = []
        tab.cancel_scheduled_followups_requested.connect(lambda: fired.append(1))
        assert tab.followup_cancel_all_btn.parent() is tab.followup_send_checkbox.parent()
        assert tab.followup_cancel_all_btn.text()
        tab.followup_cancel_all_btn.click()
        assert fired == [1]
        # It does not touch the brake.
        assert config.settings.followup.sending_enabled is True
    finally:
        tab.close()


# ---------------------------------------------------------------------------
# MainWindow: count, confirm, cancel
# ---------------------------------------------------------------------------

def _host(pending, running=(), cancel_result=None):
    from shared.i18n import TranslationManager

    calls = []
    host = SimpleNamespace(
        i18n=TranslationManager(str(Path(__file__).parents[1] / "translations")),
        followup_ctrl=SimpleNamespace(
            get_pending=lambda: [dict(f) for f in pending],
            get_all=lambda statuses=None: [dict(f) for f in running],
            cancel_all_pending=lambda: calls.append("cancel")
            or (cancel_result if cancel_result is not None
                else [f["id"] for f in pending]),
        ),
        scheduled_campaigns_tab=SimpleNamespace(refresh=lambda: calls.append("refresh")),
    )
    return host, calls


@pytest.fixture()
def boxes(monkeypatch):
    """Capture every message box; answer the question with ``boxes.answer``."""
    import ui.main_window as mw

    seen = SimpleNamespace(answer=None, questions=[], infos=[])
    box = mw.QMessageBox

    def question(parent, title, text, buttons=None, default=None):
        seen.questions.append((text, default))
        return seen.answer

    monkeypatch.setattr(box, "question", staticmethod(question))
    monkeypatch.setattr(box, "information",
                        staticmethod(lambda p, title, text: seen.infos.append(text)))
    monkeypatch.setattr(box, "critical",
                        staticmethod(lambda p, title, text: seen.infos.append(text)))
    return seen


def test_nothing_scheduled_says_so_and_cancels_nothing(boxes):
    from ui.main_window import MainWindow

    host, calls = _host(pending=[])
    MainWindow._on_cancel_scheduled_followups(host)

    assert calls == []
    assert boxes.questions == []
    assert boxes.infos == ["There are no scheduled follow-ups."]


def test_saying_no_cancels_nothing(boxes):
    from ui.main_window import MainWindow, QMessageBox

    boxes.answer = QMessageBox.StandardButton.No
    host, calls = _host(pending=[{"id": 1, "scheduled_date": "2026-10-20"}])
    MainWindow._on_cancel_scheduled_followups(host)

    assert calls == []


def test_the_question_names_count_and_german_date_range_and_defaults_to_no(boxes):
    from ui.main_window import MainWindow, QMessageBox

    boxes.answer = QMessageBox.StandardButton.Yes
    pending = [
        {"id": 4, "scheduled_date": "2026-11-02"},
        {"id": 2, "scheduled_date": "2026-10-06"},
        {"id": 9, "scheduled_date": "2026-10-19"},
    ]
    host, calls = _host(pending=pending, running=[{"id": 5}])
    MainWindow._on_cancel_scheduled_followups(host)

    (text, default), = boxes.questions
    assert "3" in text
    assert "06.10.2026" in text and "02.11.2026" in text, "first and last date, DD.MM.YYYY"
    assert "running" in text, "a running follow-up is named as not stopped"
    assert default == QMessageBox.StandardButton.No, "Enter must not delete"
    assert calls == ["cancel", "refresh"]
    assert boxes.infos == ["3 scheduled follow-up(s) deleted."]


def test_the_result_reports_what_was_really_cancelled(boxes):
    """One may have started between the question and the answer."""
    from ui.main_window import MainWindow, QMessageBox

    boxes.answer = QMessageBox.StandardButton.Yes
    pending = [{"id": 1, "scheduled_date": "2026-10-20"},
               {"id": 2, "scheduled_date": "2026-10-21"}]
    host, _ = _host(pending=pending, cancel_result=[2])
    MainWindow._on_cancel_scheduled_followups(host)

    assert boxes.infos == ["1 scheduled follow-up(s) deleted."]


# ---------------------------------------------------------------------------
# The Scheduled tab's views
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("status,campaign,followup", [
    ("pending", True, True),
    ("running", True, True),
    ("missed", False, False),
    ("timed_out", False, False),
    ("failed", False, False),
    ("completed", False, False),
    ("cancelled", False, False),
    ("rescheduled", False, False),
])
def test_active_is_what_still_runs(status, campaign, followup):
    from ui.tabs.scheduled_campaigns_tab import VIEW_ACTIVE, in_view

    assert in_view(VIEW_ACTIVE, status, False, False) is campaign
    assert in_view(VIEW_ACTIVE, status, False, True) is followup


def test_scheduled_followups_is_exactly_what_the_button_deletes():
    from ui.tabs.scheduled_campaigns_tab import VIEW_FUTURE_FOLLOWUPS, in_view

    assert in_view(VIEW_FUTURE_FOLLOWUPS, "pending", False, True)
    assert not in_view(VIEW_FUTURE_FOLLOWUPS, "pending", False, False), "no campaigns"
    for status in ("running", "missed", "failed", "completed", "cancelled"):
        assert not in_view(VIEW_FUTURE_FOLLOWUPS, status, False, True)


def test_rows_whose_moment_passed_have_their_own_view():
    from ui.tabs.scheduled_campaigns_tab import VIEW_ATTENTION, in_view

    for status in ("missed", "timed_out", "failed"):
        assert in_view(VIEW_ATTENTION, status, False, True)
        assert in_view(VIEW_ATTENTION, status, False, False)
    for status in ("pending", "running", "completed", "cancelled"):
        assert not in_view(VIEW_ATTENTION, status, False, False)


def test_test_rows_show_only_under_test():
    from ui.tabs.scheduled_campaigns_tab import (
        VIEW_ACTIVE, VIEW_ALL, VIEW_ATTENTION, VIEW_FUTURE_FOLLOWUPS, VIEW_TEST, in_view,
    )

    for view in (VIEW_ACTIVE, VIEW_ALL, VIEW_ATTENTION, VIEW_FUTURE_FOLLOWUPS):
        assert not in_view(view, "pending", True, True)
    assert in_view(VIEW_TEST, "completed", True, False)
    assert not in_view(VIEW_TEST, "pending", False, False)


class _Campaigns:
    def get_all(self):
        return [
            {"id": 1, "name": "Done", "profile_name": "P1", "scheduled_date": "2026-09-12",
             "time_start": "09:00", "time_end": "12:00", "status": "completed",
             "company_count": 120, "sent_count": 118},
            {"id": 2, "name": "Next", "profile_name": "P1", "scheduled_date": "2026-10-07",
             "time_start": "14:00", "time_end": "16:00", "status": "pending",
             "company_count": 90, "sent_count": 0},
            {"id": 3, "name": "Late", "profile_name": "P1", "scheduled_date": "2026-08-30",
             "time_start": "08:00", "time_end": "10:00", "status": "timed_out",
             "company_count": 9, "sent_count": 3},
        ]


class _Followups:
    def get_all(self):
        return [
            {"id": 11, "campaign_id": 1, "profile_name": "P1",
             "scheduled_date": "2026-10-19", "time_start": "09:00", "status": "pending"},
            {"id": 12, "campaign_id": 3, "profile_name": "P1",
             "scheduled_date": "2026-09-08", "time_start": "08:00", "status": "missed"},
            {"id": 13, "campaign_id": None, "profile_name": "Manual only",
             "scheduled_date": "2026-10-21", "time_start": "10:00", "status": "pending"},
        ]


def _shown(tab):
    t = tab._table
    return sorted(t.item(r, 0).text() for r in range(t.rowCount()))


def _select(tab, view):
    tab._tag_filter.setCurrentIndex(tab._tag_filter.findData(view))


def test_the_tab_opens_on_active_and_switches_views():
    from ui.tabs.scheduled_campaigns_tab import (
        VIEW_ALL, VIEW_ATTENTION, VIEW_FUTURE_FOLLOWUPS, ScheduledCampaignsTab,
    )

    tab = ScheduledCampaignsTab(_Campaigns(), _Followups())
    try:
        assert _shown(tab) == ["2", "f11", "f13"], "pending campaign + pending followups"
        _select(tab, VIEW_FUTURE_FOLLOWUPS)
        assert _shown(tab) == ["f11", "f13"]
        _select(tab, VIEW_ATTENTION)
        assert _shown(tab) == ["3", "f12"]
        _select(tab, VIEW_ALL)
        assert _shown(tab) == ["1", "2", "3", "f11", "f12", "f13"]
    finally:
        tab.close()


def test_total_and_sent_show_the_campaign_counts():
    from ui.tabs.scheduled_campaigns_tab import (
        _COL_ID, _COL_SENT, _COL_TOTAL, VIEW_ALL, ScheduledCampaignsTab,
    )

    tab = ScheduledCampaignsTab(_Campaigns(), _Followups())
    try:
        _select(tab, VIEW_ALL)
        t = tab._table
        row = next(r for r in range(t.rowCount()) if t.item(r, _COL_ID).text() == "1")
        assert t.item(row, _COL_TOTAL).text() == "120"
        assert t.item(row, _COL_SENT).text() == "118"
    finally:
        tab.close()


def test_a_profile_with_only_a_manual_followup_is_in_the_profile_filter():
    from ui.tabs.scheduled_campaigns_tab import ScheduledCampaignsTab

    tab = ScheduledCampaignsTab(_Campaigns(), _Followups())
    try:
        assert tab._profile_filter.findData("Manual only") >= 0
    finally:
        tab.close()


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-v"]))


# ---------------------------------------------------------------------------
# Scheduled tab: a failed follow-up can be closed too
# ---------------------------------------------------------------------------
#
# The customer's worry: after "delete all", missed and failed rows were still
# sitting in the table, and turning the follow-up brake back on felt like it
# would wake them up the next day. It would not - nothing but Reschedule moves
# a row back to 'pending' - but 'failed' had no Cancel button either, so there
# was no way to mark those rows done with.

class _ButtonSource:
    def __init__(self, rows):
        self.rows = rows

    def get_all(self):
        return [dict(r) for r in self.rows]


def _followup_buttons(status):
    """Labels of the action buttons the Scheduled tab offers for *status*."""
    import ui.tabs.scheduled_campaigns_tab as sct

    tab = sct.ScheduledCampaignsTab(_ButtonSource([]), _ButtonSource([]))
    try:
        widget = tab._build_followup_actions(1, status)
        return [
            widget.layout().itemAt(i).widget().text()
            for i in range(widget.layout().count())
            if isinstance(widget.layout().itemAt(i).widget(), QtWidgets.QPushButton)
        ]
    finally:
        tab.close()


@pytest.mark.parametrize("status", ["pending", "missed", "failed"])
def test_every_follow_up_that_will_not_run_can_be_cancelled(status):
    assert "Cancel" in _followup_buttons(status), (
        f"a '{status}' follow-up must be closable from the table"
    )


@pytest.mark.parametrize("status", ["running", "completed", "cancelled"])
def test_a_finished_or_running_follow_up_offers_no_cancel(status):
    assert "Cancel" not in _followup_buttons(status)


def test_cancelling_asks_first_and_emits_the_id(monkeypatch):
    import ui.tabs.scheduled_campaigns_tab as sct

    tab = sct.ScheduledCampaignsTab(_ButtonSource([]), _ButtonSource([]))
    try:
        yes = QtWidgets.QMessageBox.StandardButton.Yes
        asked = []
        monkeypatch.setattr(
            QtWidgets.QMessageBox, "question",
            staticmethod(lambda *a, **kw: asked.append(a[2]) or yes),
        )
        fired = []
        tab.cancel_followup_requested.connect(fired.append)
        tab._on_cancel_followup(42)
        assert len(asked) == 1, "it must not cancel without asking"
        assert fired == [42]
    finally:
        tab.close()


def test_the_controller_cancels_a_failed_follow_up(pg_db):
    from controllers.scheduled_followup_controller import ScheduledFollowupController

    ctrl = ScheduledFollowupController(pg_db)
    fid = pg_db.followups.create_scheduled_followup(
        campaign_id=None, profile_id="pid", profile_name="P",
        scheduled_date="2026-09-25", time_start="14:55",
    )
    pg_db.followups.update_scheduled_followup(fid, status="failed", last_error="smtp refused")

    ctrl.cancel(fid)

    assert pg_db.followups.get_scheduled_followup(fid)["status"] == "cancelled"
    # And a cancelled row is never picked up for sending again.
    assert fid not in {f["id"] for f in pg_db.followups.get_pending_followups_due()}
