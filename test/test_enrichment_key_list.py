"""The AI Enricher's status list: every AI entry in failover order, read only.

The entries are edited in Settings ▸ KI only; the AI Enricher shows what each
one is doing. Keys are synthetic; the config file lives in tmp_path.
"""

from __future__ import annotations

import os
from unittest.mock import MagicMock

import pytest
from PyQt6.QtWidgets import QApplication, QLineEdit, QPushButton

from config_manager import ConfigManager
from shared.app_config import LlmEntry
from shared.i18n import tr
from shared.i18n_keys import K

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
_APP = QApplication.instance() or QApplication([])


@pytest.fixture
def tab(tmp_path):
    from ui.tabs.enrichment_tab import EnrichmentTab

    config = ConfigManager(str(tmp_path / "config.json"))
    config.settings.llm.entries = [
        LlmEntry(provider="openai", api_key="sk-synthetic-0001", model="gpt-6-luna",
                 label="Luna"),
        LlmEntry(provider="gemini", api_key="AIzaSyntheticPool001",
                 model="gemini-3.1-flash-lite", label="Konto A")]
    widget = EnrichmentTab(MagicMock(), config)
    yield widget
    widget._key_timer.stop()
    widget.close()


def _rows(tab) -> list[str]:
    return [tab._key_list.item(row).text() for row in range(tab._key_list.count())]


def test_every_entry_is_shown_in_order_with_its_provider_and_status(tab):
    ready = tr(K.enrichment.key_ready)
    assert _rows(tab) == [
        f"1. Luna — {tr(K.settings.llm_provider_openai)} — sk-synth... — {ready}",
        f"2. Konto A — {tr(K.settings.llm_provider_gemini)} — AIzaSynt... — {ready}"]
    assert tab._keys_group.title() == tr(K.settings.llm_group)


def test_an_old_profile_key_is_shown_after_the_entries(tab):
    from shared.llm import client as llm_client

    llm_client.make_llm(tab._config.settings, [("Firma X", "AIzaSyntheticProf001")])
    tab._refresh_key_list()
    assert _rows(tab)[2].startswith("3. Firma X")
    llm_client.make_llm(tab._config.settings, [])


def test_the_list_cannot_edit_the_entries(tab):
    group = tab._keys_group
    assert group.findChildren(QLineEdit) == []
    assert group.findChildren(QPushButton) == []


def test_the_tab_keeps_no_api_key(tab):
    """Regression: the status list held every full key in a field nothing read."""
    assert not hasattr(tab, "_key_rows")
    held = repr(vars(tab))
    assert "sk-synthetic-0001" not in held and "AIzaSyntheticPool001" not in held
