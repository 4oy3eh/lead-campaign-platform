"""The AI model defaults, the rewrite of retired models, the status list texts.

gemini-3.1-flash-lite is the default for the letter text, the enrichers and
the WZ contacts; a saved gemini-2.5-flash-lite or gemini-2.0-flash is
rewritten on load with one log line each. Model ids come from the catalog,
not from code. Keys are synthetic.
"""

from __future__ import annotations

import logging
import re
from datetime import datetime
from pathlib import Path

import pytest

from config_manager import migrate_config
from shared.app_config import WzConfig
from shared.i18n import tr
from shared.i18n_keys import K
from shared.llm import catalog
from shared.llm.errors import ErrorKind
from shared.llm.failover import EntryStatus, make_entry
from workers.llm_status import entry_status_text

ROOT = Path(__file__).parent.parent
NEW = "gemini-3.1-flash-lite"


def test_the_defaults_are_the_catalog_default():
    assert catalog.default_model("gemini") == NEW
    assert WzConfig().contacts_model == NEW


@pytest.mark.parametrize("old", ["gemini-2.5-flash-lite", "gemini-2.0-flash"])
def test_a_retired_model_is_rewritten_on_load_with_one_log_line_each(caplog, old):
    config = {"gemini": {"model": old, "api_key": "AIzaSyntheticDefaults1"},
              "wz": {"contacts_model": old, "judge_model": "gemini-3.5-flash-lite"}}
    with caplog.at_level(logging.INFO, logger="config_manager"):
        assert migrate_config(config) is True
    assert [entry["model"] for entry in config["llm"]["entries"]] == [NEW]
    assert "model" not in config["gemini"]
    assert config["wz"]["contacts_model"] == NEW
    assert config["wz"]["judge_model"] == "gemini-3.5-flash-lite"
    lines = [record.getMessage() for record in caplog.records if old in record.getMessage()]
    assert len(lines) == 2
    assert any("gemini.model" in line for line in lines)
    assert any("wz.contacts_model" in line for line in lines)
    assert all("AIzaSynthetic" not in line for line in lines)
    caplog.clear()
    assert migrate_config(config) is False


def test_other_models_are_left_alone():
    entries = [{"id": "e1", "provider": "gemini", "api_key": "AIzaX",
                "model": "gemini-pro-latest", "label": ""}]
    config = {"llm": {"entries": entries}, "wz": {"contacts_model": "gemini-pro-latest"}}
    assert migrate_config(config) is False
    assert config["llm"]["entries"][0]["model"] == "gemini-pro-latest"
    assert config["wz"]["contacts_model"] == "gemini-pro-latest"


def _sources() -> list[Path]:
    packages = ("controllers", "workers", "enrichment", "ui", "shared", "validators",
                "database", "discovery")
    files = [path for package in packages for path in (ROOT / package).rglob("*.py")]
    return [path for path in files
            # WZ's cost table and its "short" profile name the models they price.
            if "wz_classifier" not in path.parts]


def test_no_retired_model_is_hardcoded_in_the_app():
    retired = re.compile(r"gemini-2\.5-flash-lite|gemini-2\.0-flash")
    offenders = [f"{path.relative_to(ROOT)}:{n}"
                 for path in _sources()
                 for n, line in enumerate(path.read_text(encoding="utf-8-sig").splitlines(), 1)
                 if retired.search(line)]
    assert offenders == []


def test_the_settings_offer_the_catalog_models():
    source = (ROOT / "ui" / "widgets" / "llm_entry_table.py").read_text(encoding="utf-8-sig")
    assert "_GEMINI_KNOWN_MODELS" not in source
    assert "catalog.models(" in source


def test_no_failure_text_names_a_model():
    from shared.ki_text_failures import CATALOG

    assert not any("gemini-" in failure.user_message for failure in CATALOG.values())


# --------------------------------------------------------------------------- #
# The status list of the AI Enricher's keys
# --------------------------------------------------------------------------- #

ENTRY = make_entry(1, "gemini", "AIzaSyntheticDefaults1", NEW, "Konto 1")
NOW = datetime(2026, 12, 8, 14, 0).timestamp()
AT_NINE = datetime(2026, 12, 9, 9, 0).timestamp()


@pytest.mark.parametrize(("state", "until", "expected"), [
    ("ready", None, tr(K.enrichment.key_ready)),
    ("cooling", NOW + 6.2, tr(K.enrichment.key_cooling, seconds=7)),
    ("down", AT_NINE, tr(K.enrichment.key_down, time="09:00")),
    (ErrorKind.QUOTA_DAY.value, AT_NINE, tr(K.enrichment.key_quota_day, time="09:00")),
    (ErrorKind.SPEND_CAP.value, AT_NINE, tr(K.enrichment.key_spend_cap)),
    (ErrorKind.AUTH.value, None, tr(K.enrichment.key_rejected)),
    (ErrorKind.MODEL.value, None, tr(K.enrichment.key_model_missing)),
])
def test_each_state_has_its_text(state, until, expected):
    assert entry_status_text(EntryStatus(ENTRY, state, until), NOW) == expected


def test_the_german_status_texts():
    from shared.i18n import get_i18n

    i18n = get_i18n()
    previous = i18n.current_language
    i18n.set_language("de")
    try:
        assert [tr(key) for key in (K.enrichment.key_ready, K.enrichment.key_spend_cap,
                                    K.enrichment.key_rejected,
                                    K.enrichment.key_model_missing)] == [
            "bereit", "Ausgabenlimit erreicht, neuer Versuch morgen", "Schlüssel abgelehnt",
            "Modell nicht verfügbar"]
        assert tr(K.enrichment.key_cooling, seconds=7) == "wartet noch 7 s"
        assert tr(K.enrichment.key_quota_day, time="09:00") == (
            "Tageslimit erreicht, wieder ab 09:00 Uhr")
        assert tr(K.enrichment.key_down, time="09:00") == "gestört, neuer Versuch ab 09:00 Uhr"
        assert tr(K.enrichment.ai_stopped_no_entry_answers) == (
            "Anreicherung gestoppt: Kein KI-Eintrag kann gerade antworten (Schlüssel "
            "abgelehnt oder Modell nicht verfügbar). Bitte die Einträge unter "
            "„Einstellungen ▸ KI“ prüfen, dann erneut starten.")
        assert tr(K.enrichment.ai_stopped_entries_out, time="09:00") == (
            "Anreicherung gestoppt: Alle KI-Einträge haben ihr Limit erreicht oder sind "
            "gesperrt. Ab 09:00 Uhr erneut starten.")
    finally:
        i18n.set_language(previous)


# --------------------------------------------------------------------------- #
# The key list shows the entries in failover order (entry 1 = gemini.api_key)
# --------------------------------------------------------------------------- #

def test_the_key_list_shows_the_entries_in_failover_order():
    from shared.app_config import LlmConfig, LlmEntry
    from shared.llm.failover import FailoverList, list_entries
    from workers.llm_status import key_list_rows

    llm = LlmConfig(entries=[
        LlmEntry(api_key="AIzaSyntheticSingle1", model="gemini-test-model", label="Default"),
        LlmEntry(api_key="AIzaSyntheticPool001", model="gemini-test-model", label="Konto A")])
    entries = FailoverList(list_entries(llm, [("Firma X", "AIzaSyntheticFirm001")]))
    rows = key_list_rows(entries.statuses(), NOW)
    ready, gemini = tr(K.enrichment.key_ready), tr(K.settings.llm_provider_gemini)
    assert rows == [
        f"1. Default — {gemini} — AIzaSynt... — {ready}",
        f"2. Konto A — {gemini} — AIzaSynt... — {ready}",
        f"3. Firma X — {gemini} — AIzaSynt... — {ready}"]
    # Only the text: no key is handed to the UI.
    assert all(isinstance(row, str) and "Single1" not in row for row in rows)
