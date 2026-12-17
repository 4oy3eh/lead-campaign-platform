"""The AI entry list in the settings (``llm.entries``) and the move of the old Gemini keys.

Every file is synthetic and lives in pytest's temporary directory; keys are
made up. Nothing is sent.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

import config_manager
from config_manager import ConfigManager, ReadOnlyConfig, migrate_config
from shared.app_config import AppConfig, LlmConfig, LlmEntry
from shared.llm import catalog
from shared.llm import client as llm_client
from shared.llm.failover import list_entries

DEFAULT = catalog.default_model("gemini")

OLD = {
    "gemini": {
        "api_key": "AIzaSyntheticSingle1",
        "api_keys": [
            {"key": "AIzaSyntheticPool001", "label": "Konto A"},
            {"key": "AIzaSyntheticSingle1", "label": "Doppelt"},
            {"key": "  ", "label": "leer"},
            {"key": "AIzaSyntheticPool002", "label": ""},
        ],
        "model": "gemini-2.5-flash-lite",
        "timeout": 30,
        "prompt_file": "prompts/ki_personalization.txt",
        "requests_per_minute": 5,
    },
    "smtp": {"host": "mail.example"},
}


@pytest.fixture
def path(tmp_path: Path) -> Path:
    return tmp_path / "config.json"


def _write(path: Path, data: object) -> None:
    path.write_text(json.dumps(data), encoding="utf-8")


# --------------------------------------------------------------------------- #
# Migration
# --------------------------------------------------------------------------- #

def test_the_old_keys_become_ordered_unique_entries_with_labels(path):
    _write(path, OLD)
    entries = ConfigManager(str(path)).settings.llm.entries
    assert [(e.provider, e.api_key, e.label, e.model) for e in entries] == [
        ("gemini", "AIzaSyntheticSingle1", "Default", DEFAULT),
        ("gemini", "AIzaSyntheticPool001", "Konto A", DEFAULT),
        ("gemini", "AIzaSyntheticPool002", "", DEFAULT),
    ]
    assert len({entry.id for entry in entries}) == 3


def test_the_old_keys_leave_the_file_which_is_written_once_after_its_backup(path, monkeypatch):
    _write(path, OLD)
    writes: list = []
    real = config_manager.write_json_atomic
    monkeypatch.setattr(config_manager, "write_json_atomic",
                        lambda *args, **kw: writes.append(args) or real(*args, **kw))
    ConfigManager(str(path))
    assert len(writes) == 1
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert not {"api_key", "api_keys", "model", "timeout"} & saved["gemini"].keys()
    assert saved["gemini"]["requests_per_minute"] == 5
    assert saved["gemini"]["prompt_file"] == "prompts/ki_personalization.txt"
    assert len(saved["llm"]["entries"]) == 3
    # The file as it was before the move is the backup.
    assert json.loads(path.with_name("config.json.bak").read_text(encoding="utf-8")) == OLD


def test_the_move_happens_once(path):
    _write(path, OLD)
    first = [entry.id for entry in ConfigManager(str(path)).settings.llm.entries]
    before = path.read_bytes()
    second = [entry.id for entry in ConfigManager(str(path)).settings.llm.entries]
    assert first == second
    assert path.read_bytes() == before


def test_a_key_typed_in_an_old_version_is_appended_once(path, caplog):
    """An old app version writes gemini.api_key(s) again."""
    caplog.set_level("INFO", logger="config_manager")
    luna = {"id": "e1", "provider": "openai", "api_key": "sk-synthetic-0001",
            "model": "gpt-6-luna", "label": "Luna"}
    gemini = {"id": "e2", "provider": "gemini", "api_key": "AIzaSyntheticKnown01",
              "model": "gemini-pro-latest", "label": "Bekannt"}
    _write(path, {"llm": {"entries": [luna, gemini]},
                  "gemini": {"api_key": "AIzaSyntheticKnown01",
                             "api_keys": [{"key": "AIzaSyntheticNew0001", "label": "Neu"},
                                          {"key": "AIzaSyntheticNew0001", "label": "doppelt"}]}})
    entries = ConfigManager(str(path)).settings.llm.entries
    assert [(e.provider, e.api_key, e.model, e.label) for e in entries] == [
        ("openai", "sk-synthetic-0001", "gpt-6-luna", "Luna"),
        ("gemini", "AIzaSyntheticKnown01", "gemini-pro-latest", "Bekannt"),
        ("gemini", "AIzaSyntheticNew0001", DEFAULT, "Neu"),
    ]
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert not {"api_key", "api_keys"} & saved["gemini"].keys()
    assert "AIzaSyntheticNew0001" not in caplog.text
    assert "1 " in caplog.text
    # The next start finds nothing to add.
    again = ConfigManager(str(path)).settings.llm.entries
    assert [e.api_key for e in again] == [e.api_key for e in entries]


def test_an_old_single_key_is_appended_with_the_label_default():
    data = {"gemini": {"api_key": "AIzaSyntheticOld0001"},
            "llm": {"entries": [{"id": "e1", "provider": "openai",
                                 "api_key": "sk-synthetic-0001", "model": "gpt-6-luna",
                                 "label": "Luna"}]}}
    assert migrate_config(data) is True
    assert "api_key" not in data["gemini"]
    assert [(e["id"] == "e1", e["api_key"], e["label"]) for e in data["llm"]["entries"]] == [
        (True, "sk-synthetic-0001", "Luna"), (False, "AIzaSyntheticOld0001", "Default")]
    assert migrate_config(data) is False


def test_a_config_without_keys_gets_no_entries(path):
    _write(path, {"gemini": {"model": "gemini-3.1-flash-lite"}})
    assert ConfigManager(str(path)).settings.llm.entries == []


def test_a_retired_model_of_an_entry_is_rewritten(caplog):
    caplog.set_level("INFO", logger="config_manager")
    data = {"llm": {"entries": [{"id": "e1", "provider": "gemini", "api_key": "AIzaX",
                                 "model": "gemini-2.0-flash", "label": ""}]}}
    assert migrate_config(data) is True
    assert data["llm"]["entries"][0]["model"] == DEFAULT
    assert "gemini-2.0-flash" in caplog.text


def test_the_read_only_config_sees_the_entries_without_writing(path):
    _write(path, OLD)
    before = path.read_bytes()
    settings = ReadOnlyConfig(path).settings
    assert [entry.api_key for entry in settings.llm.entries][0] == "AIzaSyntheticSingle1"
    assert path.read_bytes() == before


def test_an_entry_never_shows_its_key():
    entry = LlmEntry(provider="claude", api_key="sk-ant-synthetic-secret", model="m")
    assert "sk-ant-synthetic-secret" not in repr(entry)
    assert "sk-ant-synthetic-secret" not in repr(LlmConfig(entries=[entry]))
    assert entry.id and entry.id != LlmEntry().id


def test_the_ai_timeout_defaults_to_60_seconds():
    assert AppConfig().llm.timeout == 60


# --------------------------------------------------------------------------- #
# The failover list from the entries
# --------------------------------------------------------------------------- #

def _llm(*rows: tuple[str, str, str, str]) -> LlmConfig:
    return LlmConfig(entries=[LlmEntry(provider=p, api_key=k, model=m, label=lab)
                              for p, k, m, lab in rows])


def test_the_list_keeps_the_users_order_across_providers():
    llm = _llm(("openai", "sk-synthetic-1", "gpt-6-luna", "Luna"),
               ("gemini", "AIzaSynthetic1", "gemini-3.1-flash-lite", "G1"),
               ("claude", "sk-ant-synthetic-1", "claude-haiku-5-5", "Haiku"),
               ("gemini", "AIzaSynthetic1", "gemini-pro-latest", "G1 pro"))
    entries = list_entries(llm)
    assert [(e.number, e.provider, e.model, e.label) for e in entries] == [
        (1, "openai", "gpt-6-luna", "Luna"),
        (2, "gemini", "gemini-3.1-flash-lite", "G1"),
        (3, "claude", "claude-haiku-5-5", "Haiku"),
        (4, "gemini", "gemini-pro-latest", "G1 pro"),
    ]


def test_empty_keys_unknown_providers_and_repeats_are_left_out():
    llm = _llm(("gemini", "", "m", "leer"), ("mistral", "k", "m", "?"),
               ("gemini", "AIzaSynthetic1", "m", "A"), ("gemini", " AIzaSynthetic1 ", "m", "B"))
    assert [e.label for e in list_entries(llm)] == ["A"]


def test_an_old_profile_key_is_appended_as_a_gemini_entry():
    llm = _llm(("claude", "sk-ant-synthetic-1", "claude-haiku-5-5", "Haiku"),
               ("gemini", "AIzaSynthetic1", "gemini-pro-latest", "G1"))
    entries = list_entries(llm, [("Firma A", "AIzaFirmA0000"), ("Firma B", "AIzaSynthetic1")])
    assert [(e.provider, e.label, e.model) for e in entries] == [
        ("claude", "Haiku", "claude-haiku-5-5"), ("gemini", "G1", "gemini-pro-latest"),
        ("gemini", "Firma A", "gemini-pro-latest")]


def test_make_llm_builds_the_list_from_the_entries_with_their_timeout():
    settings = AppConfig.model_validate({"llm": {"timeout": 75, "entries": [
        {"provider": "openai", "api_key": "sk-synthetic-1", "model": "gpt-6-luna",
         "label": "Luna"}]}})
    llm = llm_client.make_llm(settings, [])
    assert [(e.provider, e.label) for e in llm.entries.entries] == [("openai", "Luna")]
    assert llm._timeout == 75
