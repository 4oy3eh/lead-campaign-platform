"""Settings ▸ KI: the AI entry table (add, remove, up, down, edit, save).

Keys are synthetic; the config file lives in tmp_path; nothing is sent.
"""

from __future__ import annotations

import json
import os
from collections.abc import Iterator
from pathlib import Path

import pytest
from PyQt6.QtWidgets import QApplication, QLineEdit, QMessageBox

from config_manager import ConfigManager
from shared.i18n import tr
from shared.i18n_keys import K
from shared.llm import catalog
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
    widget._llm_status_timer.stop()
    widget.close()


@pytest.fixture
def shown(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    messages: list[tuple[str, str]] = []
    for kind in ("information", "critical", "warning"):
        monkeypatch.setattr(QMessageBox, kind, staticmethod(
            lambda _parent, _title, text, kind=kind: messages.append((kind, text))))
    monkeypatch.setattr(QMessageBox, "question", staticmethod(
        lambda *_args: QMessageBox.StandardButton.Yes))
    return messages


def _add(tab: SettingsTab, provider: str, key: str, label: str = "",
         model: str | None = None) -> None:
    table = tab.llm_table
    table.add_entry()
    table.provider_combo.setCurrentIndex(table.provider_combo.findData(provider))
    table.key_input.setText(key)
    table.key_input.textEdited.emit(key)
    if model is not None:
        table.model_combo.setCurrentText(model)
    table.label_input.setText(label)
    table.label_input.textEdited.emit(label)


def _saved(path: Path) -> list[dict]:
    return json.loads(path.read_text(encoding="utf-8"))["llm"]["entries"]


def test_add_edit_and_save_round_trip(tab, path, shown):
    _add(tab, "openai", "sk-synthetic-0001", "Luna")
    _add(tab, "gemini", "AIzaSynthetic0002", "Konto 2")
    _add(tab, "claude", "sk-ant-synthetic-0003", "Haiku")
    tab._save_gemini_settings()
    assert [(e["provider"], e["api_key"], e["model"], e["label"]) for e in _saved(path)] == [
        ("openai", "sk-synthetic-0001", "gpt-6-luna", "Luna"),
        ("gemini", "AIzaSynthetic0002", "gemini-3.1-flash-lite", "Konto 2"),
        ("claude", "sk-ant-synthetic-0003", "claude-haiku-5-5", "Haiku"),
    ]
    assert shown == [("information", f"✅ {tr(K.settings.settings_saved)}")]
    reopened = SettingsTab(ConfigManager(str(path)))
    assert reopened.llm_table.table.rowCount() == 3
    assert reopened.llm_table.table.item(0, 3).text() == "sk-synth…"
    reopened._llm_status_timer.stop()
    reopened.close()


def test_up_down_and_remove_reorder_the_list(tab, path, shown):
    for n in (1, 2, 3):
        _add(tab, "gemini", f"AIzaSynthetic000{n}", f"Konto {n}")
    table = tab.llm_table
    table.select(2)
    table.move_entry(-1)
    table.move_entry(-1)
    table.select(1)
    table.move_entry(1)
    table.select(0)
    table.remove_entry()
    tab._save_gemini_settings()
    assert [e["label"] for e in _saved(path)] == ["Konto 2", "Konto 1"]


def test_removal_asks_first_and_names_the_entry(tab, monkeypatch):
    _add(tab, "gemini", "AIzaSynthetic0001", "Konto 1")
    asked: list[str] = []
    monkeypatch.setattr(QMessageBox, "question", staticmethod(
        lambda _parent, _title, text: asked.append(text) or QMessageBox.StandardButton.No))
    tab.llm_table.remove_entry()
    assert asked == [tr(K.settings.llm_remove_confirm, nr=1, label="Konto 1")]
    assert tab.llm_table.table.rowCount() == 1


@pytest.mark.parametrize(("rows", "text"), [
    ([("gemini", "")], K.settings.llm_need_key),
    ([("gemini", "AIzaSynthetic0001"), ("gemini", "AIzaSynthetic0001")],
     K.settings.llm_duplicate),
])
def test_an_unusable_row_is_named_and_nothing_is_saved(tab, path, shown, rows, text):
    for provider, key in rows:
        _add(tab, provider, key)
    tab._save_gemini_settings()
    assert shown == [("warning", tr(text))]
    assert tab.llm_table.table.currentRow() == len(rows) - 1
    assert not path.exists() or _saved(path) == []


def test_a_row_without_a_model_is_named(tab, shown):
    _add(tab, "gemini", "AIzaSynthetic0001", model="")
    tab._save_gemini_settings()
    assert shown == [("warning", tr(K.settings.llm_need_model))]


def test_the_model_list_follows_the_provider(tab):
    table = tab.llm_table
    table.add_entry()
    for provider in ("gemini", "openai", "claude"):
        table.provider_combo.setCurrentIndex(table.provider_combo.findData(provider))
        offered = [table.model_combo.itemText(i) for i in range(table.model_combo.count())]
        assert offered == [model.id for model in catalog.models(provider)]
        assert table.model_combo.currentText() == catalog.default_model(provider)
    assert table.model_combo.isEditable()
    assert table.model_combo.toolTip() == tr(K.settings.llm_model_tip)
    assert table.key_input.placeholderText() == tr(K.settings.llm_key_ph_claude)


def test_the_key_is_typed_blind_and_never_shown_whole(tab):
    _add(tab, "claude", "sk-ant-synthetic-secret-0001", "Haiku")
    table = tab.llm_table
    assert table.key_input.echoMode() == QLineEdit.EchoMode.Password
    cells = [table.table.item(0, column).text() for column in range(table.table.columnCount())]
    assert all("secret" not in cell for cell in cells)


def test_an_empty_list_says_what_is_missing(tab):
    table = tab.llm_table
    assert table.table.rowCount() == 0
    assert not table.empty_hint.isHidden()
    assert table.empty_hint.text() == tr(K.common.ai_no_entries)
    assert table.hint_order.text() == tr(K.settings.llm_hint_order)
    assert table.hint_gemini.text() == tr(K.settings.llm_hint_gemini_only)


def test_a_saved_entry_shows_its_status(tab, shown):
    _add(tab, "openai", "sk-synthetic-0001", "Luna")
    tab._save_gemini_settings()
    assert tab.llm_table.table.item(0, 5).text() == tr(K.enrichment.key_ready)
