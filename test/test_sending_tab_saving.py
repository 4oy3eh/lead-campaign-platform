"""What the Email Campaign tab saves in config.json, and what it says when that fails."""

from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest  # noqa: E402
from PyQt6 import QtWidgets  # noqa: E402

from config_manager import ConfigManager  # noqa: E402
from ui.tabs.sending_tab import SendingTab  # noqa: E402

_APP = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])


def test_each_profile_has_its_own_filters(make_config):
    config = make_config({"email_filters": {"firm-a": {"plz": "10115"}, "firm-c": {"plz": "1"}},
                          "email_filter": {"plz": "99999"}})
    tab = SendingTab(config)
    shown = tab._filter_widget._plz
    tab.set_profile_id("firm-a")
    assert shown.text() == "10115"
    tab.set_profile_id("firm-b")
    assert shown.text() == "99999", "never saved its own: the legacy filters"

    shown.setText("20095")  # saved with a delay, or with the next change
    tab._filter_widget._require_ceo.toggle()
    tab.set_profile_id("firm-a")
    assert shown.text() == "10115"
    saved = ConfigManager(config.config_file).settings.email_filters
    assert {key: state["plz"] for key, state in saved.items()} == {
        "firm-a": "10115", "firm-b": "20095", "firm-c": "1"}


def test_only_the_save_button_reports_a_failed_save(make_config, monkeypatch: pytest.MonkeyPatch):
    """A message at the start of a campaign would hold it up."""
    shown: list[str] = []
    monkeypatch.setattr(QtWidgets.QMessageBox, "critical",
                        staticmethod(lambda _parent, _title, text: shown.append(text)))
    config = make_config({})
    monkeypatch.setattr(config, "save", lambda: False)
    tab = SendingTab(config)
    tab.set_profile_id("firm-a")
    tab._filter_widget._require_ceo.toggle()
    tab.persist_letter_date_pins()
    assert shown == []
    tab.save_settings_btn.click()
    assert len(shown) == 1
