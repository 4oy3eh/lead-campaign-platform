#!/usr/bin/env python3
"""The followup table must send to the rows the user ticked, sorted or not.

Regression: ticked rows were mapped back to companies by
their visual row number. After a click on a column header the rows move, so
ticking "Alpha" sent the followup to whichever firm had been loaded first.

Run:
    python -m pytest test/test_followup_tab_selection.py -v
"""

import os
import sys

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from types import SimpleNamespace

import pytest  # noqa: E402

QtWidgets = pytest.importorskip("PyQt6.QtWidgets")

from PyQt6.QtCore import Qt  # noqa: E402

from ui.tabs.followup_tab import _COL_CHECK, _COL_COMPANY, FollowupTab  # noqa: E402

NAMES = ["Zeta", "Alpha", "Mitte"]

# Module-level reference: an unreferenced QApplication is collected at once
# and the first widget then takes the interpreter down with it.
_APP = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])


@pytest.fixture()
def tab(make_config):
    widget = FollowupTab(object(), make_config({}), {}, {}, "pdf", profile_name="p")
    data = [
        {"company_name": n, "email": f"{n}@x.de", "ceo_name": "", "days_passed": 8,
         "sent_at": None, "email_sent_id": i}
        for i, n in enumerate(NAMES)
    ]
    widget.companies_data = data
    widget._populate_table(data)
    return widget


def _tick(tab, name):
    for row in range(tab.table.rowCount()):
        if tab.table.item(row, _COL_COMPANY).text() == name:
            tab.table.cellWidget(row, _COL_CHECK).setChecked(True)
            return row
    raise AssertionError(name)


def test_selection_follows_sorted_rows(tab):
    tab.table.sortByColumn(_COL_COMPANY, Qt.SortOrder.AscendingOrder)
    _tick(tab, "Alpha")
    assert [c["company_name"] for c in tab._get_selected_companies()] == ["Alpha"]


def test_selection_survives_reload_with_persisted_sort(tab):
    tab.table.sortByColumn(_COL_COMPANY, Qt.SortOrder.DescendingOrder)
    tab._populate_table(tab.companies_data)  # "Load" again: sort re-applies
    _tick(tab, "Mitte")
    _tick(tab, "Zeta")
    assert sorted(c["company_name"] for c in tab._get_selected_companies()) == ["Mitte", "Zeta"]


def test_worker_result_paints_the_right_row(tab):
    tab.table.sortByColumn(_COL_COMPANY, Qt.SortOrder.AscendingOrder)
    _tick(tab, "Mitte")
    selected = tab._get_selected_companies()
    by_identity = {id(c): i for i, c in enumerate(tab.companies_data)}
    tab._sending_data_indices = [by_identity[id(c)] for c in selected]
    tab._campaign_profile_id = tab.profile_name
    tab._on_company_skipped(0, "Mitte")
    row = tab._sending_row(0)
    assert tab.table.item(row, _COL_COMPANY).text() == "Mitte"


# ---------------------------------------------------------------------------
# The up-front decision: nothing to open a mailbox with → nothing starts
#
# It used to refuse the shape below as well, because the relay login is not the
# From address. That blocked every followup of all 94 customer profiles while
# their replies sat in exactly that relay mailbox, forwarded there by alias.
# ---------------------------------------------------------------------------

RELAY_CFG = {
    "smtp_host": "mail.norvia.de",
    "smtp_user": "mailing.mailbox@portal-service.example",
    "smtp_password": "pw",
    "from_email": "anton.musterberg@muster-beratung.example",
}


@pytest.fixture()
def dialogs(monkeypatch):
    """Record warnings / confirmation questions instead of showing them."""
    import ui.tabs.followup_tab as ft

    seen = {"warning": [], "question": []}
    monkeypatch.setattr(ft.QMessageBox, "warning",
                        staticmethod(lambda *a, **k: seen["warning"].append(a[1])))
    monkeypatch.setattr(ft.QMessageBox, "question", staticmethod(
        lambda *a, **k: seen["question"].append(a[1]) or ft.QMessageBox.StandardButton.No))
    return seen


def _account(user=RELAY_CFG["smtp_user"], source="smtp"):
    """What MainWindow resolves and pushes down."""
    from shared.reply_mailbox import MailboxAccount

    return MailboxAccount(host="mail.norvia.de", port=993, user=user,
                          password="pw", own=frozenset({user}), source=source)


def test_send_on_the_inherited_relay_login_is_not_blocked(tab, dialogs):
    """The customer's shape: no IMAP fields, and the send proceeds."""
    tab.mailbox = _account()
    _tick(tab, "Alpha")
    tab.on_send_selected()
    # Reached the normal confirmation (answered "No" here) - nothing blocked it.
    assert not dialogs["warning"] and dialogs["question"]


def test_send_without_any_mailbox_warns_and_starts_nothing(tab, dialogs):
    tab.mailbox = None
    _tick(tab, "Alpha")
    tab.on_send_selected()
    assert dialogs["warning"] and not dialogs["question"]
    assert tab.followup_worker is None


def test_send_with_a_firms_own_reply_mailbox_passes_the_gate(tab, dialogs):
    tab.mailbox = _account(user="antwort@firma.de", source="firm")
    _tick(tab, "Alpha")
    tab.on_send_selected()
    assert not dialogs["warning"] and dialogs["question"]


def test_the_brake_stops_the_send_button(tab, dialogs):
    """The one send path the scheduler's gate does not cover: a person pressing Send."""
    tab.mailbox = _account()
    tab.config.settings.followup.sending_enabled = False
    _tick(tab, "Alpha")
    tab.on_send_selected()

    assert dialogs["warning"] and not dialogs["question"]
    assert tab.followup_worker is None


def test_the_brake_does_not_stop_checking_replies(tab, dialogs, monkeypatch):
    """Reading the mailbox sends nothing, and is useful precisely while paused."""
    import ui.tabs.followup_tab as ft

    tab.mailbox = _account()
    tab.config.settings.followup.sending_enabled = False
    started = []
    monkeypatch.setattr(ft, "ReplyCheckWorker",
                        lambda db, groups: SimpleNamespace(
                            **{name: SimpleNamespace(connect=lambda *a, **k: None)
                               for name in ("progress", "reply_found", "check_done",
                                            "error", "log", "finished")},
                            start=lambda: started.append(True),
                        ))
    tab.on_check_replies()

    assert started == [True]
    assert not dialogs["warning"]


def test_check_replies_without_any_mailbox_starts_no_worker(tab, dialogs):
    tab.mailbox = None
    tab.on_check_replies()
    assert dialogs["warning"] and tab.imap_worker is None


def test_both_buttons_read_the_same_mailbox(tab, dialogs, monkeypatch, make_config):
    """The divergence that shipped: two buttons, two mailboxes.

    "Check replies" used to resolve from the raw ``config["smtp"]`` mirror,
    which holds only the active profile's own section - so an app-wide reply
    mailbox was invisible to it while "Send followup" honoured it. A firm whose
    only mailbox is the app-wide one therefore passed the send gate and then
    had its replies looked for in a different mailbox, or none.
    """
    import ui.tabs.followup_tab as ft

    archive = "archiv@portal-service.example"
    tab.mailbox = _account(user=archive, source="app")
    tab.smtp_config = {**RELAY_CFG, "imap_user": archive, "imap_password": "pw"}
    # The stale mirror the old code read - deliberately naming a third mailbox,
    # so a regression cannot pass by coincidence.
    tab.config = make_config({"smtp": {"host": "mail.norvia.de",
                                       "user": "wrong@example.invalid",
                                       "password": "pw",
                                       "from_email": RELAY_CFG["from_email"]}})

    built = {}

    class _Signal:
        def connect(self, *a, **k):
            pass

    class _Worker:
        def __init__(self, db, groups):
            built["groups"] = groups

        def __getattr__(self, name):
            # Every signal the tab wires up, and every method it calls.
            return _Signal() if name.islower() and not name.startswith("start") else self

        def start(self):
            pass

    monkeypatch.setattr(ft, "ReplyCheckWorker", _Worker)
    tab.on_check_replies()

    assert not dialogs["warning"], "the app-wide mailbox is a usable mailbox"
    assert built["groups"] is tab.reply_groups, "the groups MainWindow resolved"
    assert tab.mailbox.user == archive, "not the stale config[\"smtp\"] mirror"
