#!/usr/bin/env python3
"""The Scheduled tab sorts by what each column means, not by its text.

What it did before:

- it opened sorted by the hidden ID column, as text, descending - every
  followup ("f45" > "f12") above every campaign ("100" < "9"), in no order a
  person could see;
- the date is shown as DD.MM.YYYY, and as text that sorts by DAY first, so
  05.10. came before 08.09. - "day and month look mixed up";
- Total / Sent sorted "118" before "9".

Run:
    python -m pytest test/test_scheduled_tab_sorting.py -v
"""

import os
import sys

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest  # noqa: E402

QtWidgets = pytest.importorskip("PyQt6.QtWidgets")

from PyQt6.QtCore import Qt  # noqa: E402

from ui.tabs import scheduled_campaigns_tab as st  # noqa: E402

_APP = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

ASC = Qt.SortOrder.AscendingOrder
DESC = Qt.SortOrder.DescendingOrder


def _campaign(cid, date, start="09:00", status="completed", name=None,
              total=0, sent=0, profile="P1"):
    return {"id": cid, "name": name or f"Kampagne {cid}", "profile_name": profile,
            "scheduled_date": date, "time_start": start, "time_end": "18:00",
            "status": status, "company_count": total, "sent_count": sent}


def _followup(fid, date, start="09:00", status="pending", campaign_id=None,
              sent=0, profile="P1"):
    return {"id": fid, "campaign_id": campaign_id, "profile_name": profile,
            "scheduled_date": date, "time_start": start, "status": status,
            "sent_count": sent}


class _Source:
    def __init__(self, rows):
        self.rows = rows

    def get_all(self):
        return [dict(r) for r in self.rows]


def _tab(campaigns=(), followups=(), view=st.VIEW_ALL):
    tab = st.ScheduledCampaignsTab(_Source(list(campaigns)), _Source(list(followups)))
    tab._tag_filter.setCurrentIndex(tab._tag_filter.findData(view))
    return tab


def _column(tab, col):
    t = tab._table
    return [t.item(r, col).text() for r in range(t.rowCount())]


def _ids(tab):
    return _column(tab, st._COL_ID)


# ---------------------------------------------------------------------------
# Dates
# ---------------------------------------------------------------------------

def test_it_opens_sorted_by_date_soonest_first_across_months():
    """The customer's case: 05.10. must not come before 08.09."""
    tab = _tab(
        campaigns=[_campaign(100, "2026-10-05"), _campaign(9, "2026-09-08")],
        followups=[_followup(45, "2026-10-19"), _followup(4, "2026-09-12")],
    )
    try:
        assert _column(tab, st._COL_DATE) == [
            "08.09.2026", "12.09.2026", "05.10.2026", "19.10.2026",
        ]
        header = tab._table.horizontalHeader()
        assert (header.sortIndicatorSection(), header.sortIndicatorOrder()) == (
            st._COL_DATE, ASC,
        )
    finally:
        tab.close()


def test_on_the_same_day_the_start_time_decides():
    tab = _tab(
        campaigns=[_campaign(1, "2026-10-07", start="14:00")],
        followups=[_followup(2, "2026-10-07", start="08:30"),
                   _followup(3, "2026-10-07", start="11:00")],
    )
    try:
        assert _ids(tab) == ["f2", "f3", "1"]
    finally:
        tab.close()


def test_date_descending_is_the_exact_reverse():
    tab = _tab(
        campaigns=[_campaign(1, "2026-08-30"), _campaign(2, "2026-10-05")],
        followups=[_followup(3, "2026-09-08")],
    )
    try:
        tab._table.sortByColumn(st._COL_DATE, DESC)
        assert _ids(tab) == ["2", "f3", "1"]
    finally:
        tab.close()


# ---------------------------------------------------------------------------
# Numbers and blanks
# ---------------------------------------------------------------------------

def test_counts_sort_as_numbers_and_blank_stays_at_the_bottom():
    tab = _tab(
        campaigns=[_campaign(1, "2026-09-01", total=120),
                   _campaign(2, "2026-09-02", total=9),
                   _campaign(3, "2026-09-03", total=90)],
        followups=[_followup(4, "2026-09-04")],  # Total shows "—"
    )
    try:
        tab._table.sortByColumn(st._COL_TOTAL, ASC)
        assert _column(tab, st._COL_TOTAL) == ["9", "90", "120", "—"]
        tab._table.sortByColumn(st._COL_TOTAL, DESC)
        assert _column(tab, st._COL_TOTAL) == ["120", "90", "9", "—"]
    finally:
        tab.close()


def test_a_followup_that_sent_something_sorts_by_that_number():
    tab = _tab(
        campaigns=[_campaign(1, "2026-09-01", sent=12)],
        followups=[_followup(2, "2026-09-02", status="completed", sent=7),
                   _followup(3, "2026-09-03")],  # nothing sent yet: "—"
    )
    try:
        tab._table.sortByColumn(st._COL_SENT, DESC)
        assert _column(tab, st._COL_SENT) == ["12", "7", "—"]
    finally:
        tab.close()


# ---------------------------------------------------------------------------
# Status, name, profile
# ---------------------------------------------------------------------------

def test_status_sorts_by_meaning_not_alphabet():
    statuses = ["completed", "cancelled", "missed", "pending", "running", "failed"]
    tab = _tab(followups=[
        _followup(i, f"2026-09-{10 + i:02d}", status=s) for i, s in enumerate(statuses)
    ])
    try:
        tab._table.sortByColumn(st._COL_STATUS, ASC)
        assert _column(tab, st._COL_STATUS) == [
            "running", "pending", "missed", "failed", "completed", "cancelled",
        ]
    finally:
        tab.close()


def test_sorting_by_name_puts_a_followup_right_after_its_campaign():
    tab = _tab(
        campaigns=[_campaign(1, "2026-09-01", name="Berlin"),
                   _campaign(2, "2026-09-02", name="Aachen")],
        followups=[_followup(3, "2026-09-15", campaign_id=1),
                   _followup(4, "2026-09-16", campaign_id=2)],
    )
    try:
        tab._table.sortByColumn(st._COL_NAME, ASC)
        assert _ids(tab) == ["2", "f4", "1", "f3"]
    finally:
        tab.close()


def test_umlauts_sort_with_their_letter_and_case_is_ignored():
    tab = _tab(campaigns=[
        _campaign(1, "2026-09-01", name="zeitarbeit"),
        _campaign(2, "2026-09-02", name="Ärzte Süd"),
        _campaign(3, "2026-09-03", name="Bau"),
    ])
    try:
        tab._table.sortByColumn(st._COL_NAME, ASC)
        assert _column(tab, st._COL_NAME) == ["Ärzte Süd", "Bau", "zeitarbeit"]
    finally:
        tab.close()


def test_ties_on_profile_stay_in_date_order():
    tab = _tab(campaigns=[
        _campaign(1, "2026-10-01", profile="Beta"),
        _campaign(2, "2026-09-01", profile="Alpha"),
        _campaign(3, "2026-08-01", profile="Beta"),
    ])
    try:
        tab._table.sortByColumn(st._COL_PROFILE, ASC)
        assert _ids(tab) == ["2", "3", "1"]
    finally:
        tab.close()


# ---------------------------------------------------------------------------
# The chosen sort survives
# ---------------------------------------------------------------------------

def test_the_chosen_sort_survives_a_refresh_and_a_view_switch():
    tab = _tab(campaigns=[_campaign(1, "2026-09-01", total=5),
                          _campaign(2, "2026-09-02", total=50)])
    try:
        tab._table.sortByColumn(st._COL_TOTAL, DESC)
        tab.refresh()
        tab._tag_filter.setCurrentIndex(tab._tag_filter.findData(st.VIEW_TEST))
        tab._tag_filter.setCurrentIndex(tab._tag_filter.findData(st.VIEW_ALL))
        assert _ids(tab) == ["2", "1"]
    finally:
        tab.close()


def test_clicking_actions_puts_the_previous_sort_back():
    """Buttons have nothing to order by."""
    tab = _tab(campaigns=[_campaign(1, "2026-10-01"), _campaign(2, "2026-09-01")])
    try:
        tab._table.sortByColumn(st._COL_ACTIONS, ASC)
        _APP.processEvents()
        header = tab._table.horizontalHeader()
        assert header.sortIndicatorSection() == st._COL_DATE
        assert _ids(tab) == ["2", "1"]
    finally:
        tab.close()


def test_the_row_keeps_its_own_buttons_when_sorted():
    """The Actions cell is a widget, not an item - it must move with its row."""
    tab = _tab(campaigns=[_campaign(1, "2026-10-01", status="pending"),
                          _campaign(2, "2026-09-01", status="completed")])
    try:
        tab._table.sortByColumn(st._COL_DATE, DESC)
        t = tab._table
        for r in range(t.rowCount()):
            buttons = [b.text() for b in
                       t.cellWidget(r, st._COL_ACTIONS).findChildren(QtWidgets.QPushButton)]
            pending = t.item(r, st._COL_STATUS).text() == "pending"
            # Only a pending campaign has the CSV export.
            assert ("CSV" in buttons) is pending
    finally:
        tab.close()


def test_a_row_without_a_date_counts_as_blank():
    keys = st.row_sort_keys(
        {"id": 1, "scheduled_date": None}, is_followup=False, base_name="x",
        status="pending", total=None, sent=None,
    )
    assert keys[st._COL_DATE][0] is None
    assert keys[st._COL_TOTAL][0] is None


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-v"]))
