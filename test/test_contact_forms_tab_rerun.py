"""After a run the Contact Forms tab sends nothing until the list is loaded again.

It kept the list and enabled "Send" again, so a second click submitted the
same forms a second time. Synthetic firms; no database, no browser.
"""

from __future__ import annotations

import os
from collections.abc import Callable
from types import SimpleNamespace

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6 import QtWidgets  # noqa: E402
from PyQt6.QtCore import QTime  # noqa: E402

from shared.i18n import tr  # noqa: E402
from shared.i18n_keys import K  # noqa: E402
from ui.main_window import MainWindow  # noqa: E402
from ui.tabs.contact_forms_tab import ContactFormsTab  # noqa: E402

_APP = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

FIRM = {"company_id": 1, "name": "Muster GmbH", "form_status": "ready"}


@pytest.fixture
def tab(make_config, monkeypatch: pytest.MonkeyPatch) -> ContactFormsTab:
    """The tab with one firm loaded; every confirmation answers Yes."""
    monkeypatch.setattr(QtWidgets.QMessageBox, "question",
                        staticmethod(lambda *_: QtWidgets.QMessageBox.StandardButton.Yes))
    db = SimpleNamespace(forms=SimpleNamespace(
        get_companies_for_forms_fast=lambda **_: [dict(FIRM)],
        get_contact_forms_stats=lambda **_: {}))
    tab = ContactFormsTab(db, make_config({}), profile_name="p")
    tab.on_load()
    return tab


def _stop_in_window(tab: ContactFormsTab) -> MainWindow:
    """The window's Stop, with no worker left to stop."""
    window = MainWindow.__new__(MainWindow)  # its methods, without the whole UI
    window.contact_forms_tab = tab
    window.campaign_registry = SimpleNamespace(get_session=lambda _pid: None)
    window._get_active_profile_id = lambda: "p"
    window._update_campaign_ui_for_profile = lambda _pid: None
    return window


def _finished(tab: ContactFormsTab) -> None:
    tab.on_worker_finished()


def _stopped(tab: ContactFormsTab) -> None:
    _stop_in_window(tab)._on_forms_stop()


def _auto_stopped(tab: ContactFormsTab) -> None:
    window = _stop_in_window(tab)
    tab.auto_stop_triggered.connect(lambda: window._on_forms_stop())
    tab.cf_auto_stop_checkbox.setChecked(True)
    tab.cf_auto_stop_time_edit.setTime(QTime(0, 0))
    tab._check_auto_stop()


def test_the_load_passes_the_test_address_set_now(make_config) -> None:
    asked: list[dict] = []
    db = SimpleNamespace(forms=SimpleNamespace(
        get_companies_for_forms_fast=lambda **kwargs: asked.append(kwargs) or [],
        get_contact_forms_stats=lambda **_: {}))
    config = make_config({"test_mode": {"test_email": "alt@example.com"}})
    tab = ContactFormsTab(db, config, profile_name="p")
    config.settings.test_mode.test_email = "neu@example.com"
    tab.on_load()
    assert [call["test_address"] for call in asked] == ["neu@example.com"]


@pytest.mark.parametrize("end", [_finished, _stopped, _auto_stopped])
def test_a_second_click_after_a_run_sends_nothing(
    tab: ContactFormsTab, end: Callable[[ContactFormsTab], None]
) -> None:
    sent: list[list] = []
    tab.send_requested.connect(lambda companies, _fast: sent.append(companies))
    tab._on_fast_send()
    end(tab)
    tab._on_fast_send()
    assert [[firm["company_id"] for firm in run] for run in sent] == [[1]]
    assert tab._filter_widget._loaded_label.text() == tr(K.forms.not_loaded)


def test_loading_again_offers_the_list_again(tab: ContactFormsTab) -> None:
    sent: list[list] = []
    tab.send_requested.connect(lambda companies, _fast: sent.append(companies))
    tab._on_fast_send()
    tab.on_worker_finished()
    tab.on_load()
    tab._on_fast_send()
    assert len(sent) == 2
