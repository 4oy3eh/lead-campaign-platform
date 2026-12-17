"""The website finder's Google search is chosen per run, off by default, never saved.

Grounding costs about $14 per 1000 searches after 5,000 free a month, so it is
a checkbox in the website finder's group of the AI Enricher. It is unchecked
whenever the tab opens and again after each run, and it never reaches the
settings. Keys are synthetic; the config file lives in tmp_path; no worker runs.
"""

from __future__ import annotations

import os
from unittest.mock import MagicMock

import pytest
from PyQt6.QtWidgets import QApplication

from config_manager import ConfigManager
from shared.app_config import LlmEntry
from shared.i18n import tr
from shared.i18n_keys import K

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
_APP = QApplication.instance() or QApplication([])


def _make_tab(config: ConfigManager):
    from ui.tabs.enrichment_tab import EnrichmentTab

    return EnrichmentTab(MagicMock(), config)


def _close(tab) -> None:
    tab._key_timer.stop()
    tab.close()


@pytest.fixture
def config(tmp_path) -> ConfigManager:
    config = ConfigManager(str(tmp_path / "config.json"))
    config.settings.llm.entries = [LlmEntry(api_key="AIzaSyntheticSingle1",
                                            model="gemini-test-model")]
    return config


@pytest.fixture
def started(monkeypatch) -> list:
    """The EnrichmentConfig of every worker the tab would start."""
    from ui.tabs import enrichment_tab

    configs: list = []
    monkeypatch.setattr(enrichment_tab, "EnrichmentWorker", lambda conf, _db: configs.append(
        conf) or MagicMock(**{"isRunning.return_value": False}))
    return configs


def _task(key: str) -> dict:
    from ui.tabs.enrichment_tab import _ALL_TASKS

    return next(task for task in _ALL_TASKS if task["key"] == key)


def test_the_checkbox_is_unchecked_whenever_the_tab_opens(config):
    tab = _make_tab(config)
    try:
        assert tab._web_search_check.text() == tr(K.enrichment.website_finder_google_search)
        assert not tab._web_search_check.isChecked()
        tab._web_search_check.setChecked(True)
    finally:
        _close(tab)
    again = _make_tab(config)
    try:
        assert not again._web_search_check.isChecked()
    finally:
        _close(again)


def test_the_run_gets_the_choice(config, started):
    tab = _make_tab(config)
    try:
        tab._on_run(_task("website_finder"))
        tab._on_finished("website_finder", {})
        tab._web_search_check.setChecked(True)
        tab._on_run(_task("website_finder"))
    finally:
        _close(tab)
    assert [conf.web_search for conf in started] == [False, True]


def test_only_the_website_finder_gets_the_choice(config, started):
    tab = _make_tab(config)
    try:
        tab._web_search_check.setChecked(True)
        tab._on_run(_task("ceo_extractor"))
    finally:
        _close(tab)
    assert started[0].web_search is False


def test_the_checkbox_is_unchecked_again_after_the_run(config, started):
    tab = _make_tab(config)
    try:
        tab._web_search_check.setChecked(True)
        tab._on_run(_task("website_finder"))
        tab._on_finished("website_finder", {"found": 1})
        assert not tab._web_search_check.isChecked()
    finally:
        _close(tab)


def test_the_choice_is_not_saved(config, started, tmp_path):
    path = tmp_path / "config.json"
    before = (path.read_bytes() if path.exists() else None, config.settings.model_dump())
    tab = _make_tab(config)
    try:
        tab._web_search_check.setChecked(True)
        tab._on_run(_task("website_finder"))
    finally:
        _close(tab)
    after = (path.read_bytes() if path.exists() else None, config.settings.model_dump())
    assert after == before
    assert "search" not in str(config.settings.model_dump()).lower()


def test_the_checkbox_text_in_german():
    from shared.i18n import get_i18n

    i18n = get_i18n()
    previous = i18n.current_language
    i18n.set_language("de")
    try:
        assert tr(K.enrichment.website_finder_google_search) == (
            "Webseiten über die Google-Suche finden (genauer, aber kostenpflichtig: "
            "ca. 14 $ je 1000 Suchen, 5000 Suchen pro Monat frei)")
    finally:
        i18n.set_language(previous)
