#!/usr/bin/env python3
""""Mark as replied" must hit the row the user ticked, sorted or not.

Regression: ticked rows were mapped back to their record by
visual row number while the table had sorting enabled. After a click on a column
header the rows move but _filtered_data does not, so ticking one firm wrote
status 'in_process' to a different one — and repainted the ticked row green, so
nothing looked wrong. The firm that had really replied kept receiving followups;
the firm that was written to was excluded from the campaign for good.

followup_tab had the same defect fixed in the 2026-09-21 audit
(test_followup_tab_selection.py); tracking_tab was the table that kept it.

Run:
    python -m pytest test/test_tracking_tab_selection.py -v
"""

import os
import sys
from shared.i18n_keys import K

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest  # noqa: E402

QtWidgets = pytest.importorskip("PyQt6.QtWidgets")

from PyQt6.QtCore import Qt  # noqa: E402

import ui.tabs.tracking_tab as tt  # noqa: E402
from shared.delivery_outcome import DeliveryUnknownError  # noqa: E402
from ui.tabs.tracking_tab import (  # noqa: E402
    _CHECK_COL,
    _COMPANY_COL,
    _STATUS_COL,
    TrackingTab,
)

# Loaded in this order; sorting by name gives Alpha, Mitte, Zeta instead.
NAMES = ["Zeta", "Alpha", "Mitte"]
IDS = {"Zeta": 100, "Alpha": 101, "Mitte": 102}

# Module-level reference: an unreferenced QApplication is collected at once
# and the first widget then takes the interpreter down with it.
_APP = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])


class _FakeDB:
    """Records status writes instead of performing them."""

    def __init__(self) -> None:
        self.updates: list[tuple] = []

    @property
    def sending(self):
        """This fake also plays the ``db.sending`` repository."""
        return self

    def update_email_status(self, email_id, status, profile_name=None):
        self.updates.append((email_id, status, profile_name))


@pytest.fixture()
def tab(monkeypatch):
    # __init__ schedules load_history on a zero timer; it would hit the fake DB
    # if anything pumped the event loop during the test.
    monkeypatch.setattr(TrackingTab, "load_history", lambda self: None)
    widget = TrackingTab(_FakeDB(), {"campaign": {}}, profile_name="p")
    data = [
        {
            "id": IDS[n],
            "company_name": n,
            "email_address": f"{n}@x.de",
            "sent_at": None,
            "status": "sent_1",
            "error_message": "",
            "smtp_message_id": f"<{n}@mail>",
        }
        for n in NAMES
    ]
    widget.emails_data = data
    widget._filtered_data = list(data)
    widget._rebuild_email_table()
    return widget


@pytest.fixture()
def confirm_yes(monkeypatch):
    """Answer the confirmation dialog with Yes without showing it."""
    monkeypatch.setattr(
        tt.QMessageBox,
        "question",
        staticmethod(lambda *a, **k: tt.QMessageBox.StandardButton.Yes),
    )


def _tick(tab, name: str) -> int:
    """Tick the checkbox of the row displaying *name*; return its visual row."""
    for row in range(tab.email_table.rowCount()):
        if tab.email_table.item(row, _COMPANY_COL).text() == name:
            tab.email_table.item(row, _CHECK_COL).setCheckState(Qt.CheckState.Checked)
            return row
    raise AssertionError(f"no row for {name}")


def _row_of(tab, name: str) -> int:
    for row in range(tab.email_table.rowCount()):
        if tab.email_table.item(row, _COMPANY_COL).text() == name:
            return row
    raise AssertionError(f"no row for {name}")


def test_a_mail_that_may_have_arrived_is_named_so(tab):
    tab._filtered_data[0]["error_message"] = str(DeliveryUnknownError("read timeout"))
    tab._rebuild_email_table()
    shown = {tab.email_table.item(row, tt._ERROR_COL).text() for row in range(len(NAMES))}
    assert shown == {tt.get_i18n().t(K.status.may_have_arrived, detail="read timeout"), ""}


# ============================================================================
# The record written is the record ticked
# ============================================================================


def test_unsorted_table_marks_the_ticked_company(tab, confirm_yes):
    _tick(tab, "Alpha")
    tab._on_mark_replied_clicked()
    assert tab.db.updates == [(IDS["Alpha"], "in_process", "p")]


def test_sorted_table_marks_the_ticked_company(tab, confirm_yes):
    # Visual order becomes Alpha, Mitte, Zeta; _filtered_data stays Zeta first.
    tab.email_table.sortByColumn(_COMPANY_COL, Qt.SortOrder.AscendingOrder)
    _tick(tab, "Alpha")
    tab._on_mark_replied_clicked()
    # Before the fix this wrote 100 (Zeta), the record at visual row 0.
    assert tab.db.updates == [(IDS["Alpha"], "in_process", "p")]


def test_descending_sort_marks_every_ticked_company(tab, confirm_yes):
    tab.email_table.sortByColumn(_COMPANY_COL, Qt.SortOrder.DescendingOrder)
    _tick(tab, "Mitte")
    _tick(tab, "Zeta")
    tab._on_mark_replied_clicked()
    assert sorted(u[0] for u in tab.db.updates) == sorted([IDS["Mitte"], IDS["Zeta"]])


# ============================================================================
# What the user sees matches what was written
# ============================================================================


def test_the_repainted_row_is_the_ticked_one(tab, confirm_yes):
    tab.email_table.sortByColumn(_COMPANY_COL, Qt.SortOrder.AscendingOrder)
    _tick(tab, "Mitte")
    tab._on_mark_replied_clicked()

    row = _row_of(tab, "Mitte")
    assert tab.email_table.item(row, _STATUS_COL).text() == tab.i18n.t(K.status.in_process)
    # The untouched rows keep their original status text.
    for other in ("Alpha", "Zeta"):
        other_row = _row_of(tab, other)
        assert tab.email_table.item(other_row, _STATUS_COL).text() != tab.i18n.t(
            K.status.in_process,
        )


def test_in_memory_record_follows_the_same_mapping(tab, confirm_yes):
    tab.email_table.sortByColumn(_COMPANY_COL, Qt.SortOrder.AscendingOrder)
    _tick(tab, "Alpha")
    tab._on_mark_replied_clicked()

    by_name = {c["company_name"]: c["status"] for c in tab.emails_data}
    assert by_name == {"Zeta": "sent_1", "Alpha": "in_process", "Mitte": "sent_1"}


def test_nothing_is_written_when_the_user_declines(tab, monkeypatch):
    monkeypatch.setattr(
        tt.QMessageBox,
        "question",
        staticmethod(lambda *a, **k: tt.QMessageBox.StandardButton.No),
    )
    _tick(tab, "Alpha")
    tab._on_mark_replied_clicked()
    assert tab.db.updates == []
