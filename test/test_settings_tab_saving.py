"""Every Save in the Settings tab reaches config.json, and says so when it does not."""

from __future__ import annotations

import os
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest
from PyQt6.QtWidgets import QApplication, QMessageBox

import config_manager
from config_manager import ConfigManager
from shared.i18n import tr
from shared.i18n_keys import K
from ui.tabs.settings_tab import SettingsTab

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
_APP = QApplication.instance() or QApplication([])


@pytest.fixture
def path(tmp_path: Path) -> Path:
    return tmp_path / "config.json"


@pytest.fixture
def tab(path: Path) -> Iterator[SettingsTab]:
    widget = SettingsTab(ConfigManager(str(path)))
    yield widget
    widget.close()


@pytest.fixture
def shown(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    """The messages shown: their kind and text."""
    messages: list[tuple[str, str]] = []
    for kind in ("information", "critical"):
        monkeypatch.setattr(QMessageBox, kind, staticmethod(
            lambda _parent, _title, text, kind=kind: messages.append((kind, text))))
    return messages


def _database(tab: SettingsTab) -> None:
    tab.pg_host_input.setText("db.example")
    tab.pg_port_input.setValue(6543)
    tab.pg_database_input.setText("leads")
    tab.pg_user_input.setText("app")
    tab.pg_password_input.setText("pw")
    tab.save_and_reconnect_database()


def _silent_bcc(tab: SettingsTab) -> None:
    tab.silent_bcc_input.setText("a@sender.example; b@sender.example")
    tab._save_silent_bcc()


def _reply_mailbox(tab: SettingsTab) -> None:
    tab.reply_host_input.setText(" imap.example ")
    tab.reply_user_input.setText("replies")
    tab.reply_pass_input.setText("pw")
    tab.reply_watch_checkbox.setChecked(False)
    tab.reply_interval_spin.setValue(33)
    tab._save_reply_mailbox()


def _delivery(tab: SettingsTab) -> None:
    tab.aws_region_input.setText("eu-central-1 ")
    tab.aws_key_input.setText("id")
    tab.aws_secret_input.setText("secret")
    tab.aws_confset_input.setText("set")
    tab._save_delivery_credentials()


def _gemini(tab: SettingsTab) -> None:
    table = tab.llm_table
    table.add_entry()
    table._rows[-1]["id"] = "entry-1"  # a fixed id instead of a new UUID
    table.key_input.textEdited.emit("key")
    table.model_combo.setCurrentText("some-model")
    table.label_input.textEdited.emit("label")
    tab.gemini_intro_input.setText("Hello")
    tab.privacy_filter_checkbox.setChecked(False)
    tab._save_gemini_settings()


def _batch(tab: SettingsTab) -> None:
    tab.batch_limit_input.setValue(500)
    tab.batch_workers_input.setValue(3)
    tab.batch_rpm_input.setValue(7)
    tab.recheck_days_input.setValue(30)
    tab._save_batch_settings()


SAVES = {
    _database: {"database": {
        "postgres_host": "db.example", "postgres_port": 6543, "postgres_database": "leads",
        "postgres_user": "app", "postgres_password": "pw"}},
    _silent_bcc: {"monitoring": {"silent_bcc": ["a@sender.example", "b@sender.example"]}},
    _reply_mailbox: {"mail": {
        "imap_host": "imap.example", "imap_user": "replies", "imap_password": "pw",
        "watch_enabled": False, "watch_interval_minutes": 33}},
    _delivery: {"delivery": {
        "aws_region": "eu-central-1", "aws_access_key_id": "id",
        "aws_secret_access_key": "secret", "aws_configuration_set": "set"}},
    _gemini: {"llm": {"entries": [{"id": "entry-1", "provider": "gemini", "api_key": "key",
                                   "model": "some-model", "label": "label"}],
                      "privacy_filter": False},
              "gemini": {"intro_phrase": "Hello"}},
    _batch: {"gemini": {"batch_limit": 500, "parallel_workers": 3, "requests_per_minute": 7},
             "enrichment": {"recheck_days": 30}},
}
each_save = pytest.mark.parametrize(("save", "expected"), SAVES.items(),
                                    ids=[save.__name__ for save in SAVES])


def _changed(config: ConfigManager) -> dict:
    """The settings that differ from the defaults, by section."""
    defaults = type(config.settings)().model_dump()
    return {section: changed for section, values in config.settings.model_dump().items()
            if isinstance(values, dict)
            and (changed := {key: value for key, value in values.items()
                             if value != defaults[section][key]})}


@each_save
def test_a_save_reaches_the_file(tab, path, shown, save: Callable, expected: dict):
    save(tab)
    assert _changed(ConfigManager(str(path))) == expected
    assert [kind for kind, _ in shown] == ["information"]


@each_save
def test_a_failed_save_is_reported_and_the_settings_apply(
        tab, path, shown, monkeypatch, save: Callable, expected: dict):
    def read_only(*_args: object) -> None:
        raise PermissionError("config.json")

    monkeypatch.setattr(config_manager, "write_json_atomic", read_only)
    save(tab)
    assert shown == [("critical", tr(K.settings.switch_not_saved))]
    assert _changed(tab.config) == expected
    assert not path.exists()


def test_the_privacy_filter_is_on_by_default_and_says_what_it_does(tab):
    assert tab.privacy_filter_checkbox.isChecked()
    assert tab.privacy_filter_checkbox.text() == tr(K.settings.privacy_filter_label)
    assert tab.privacy_filter_info.text() == tr(K.settings.privacy_filter_info)
