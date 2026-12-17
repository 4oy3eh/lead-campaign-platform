"""What ConfigManager does with every state config.json can be in.

Every file here is synthetic and lives in pytest's temporary directory. No test
may build ``ConfigManager()`` without a path: that reads, and can rewrite, the
``config.json`` of the current directory.
"""

from __future__ import annotations

import json
import threading
import traceback
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from pydantic import ValidationError

from config_manager import ConfigFileError, ConfigManager, ConfigValueError, ReadOnlyConfig
from shared.campaign_run_config import resolve_test_mode


@pytest.fixture
def path(tmp_path: Path) -> Path:
    """Where the test's config.json goes; it does not exist yet."""
    return tmp_path / "config.json"


def _write(path: Path, data: object) -> None:
    path.write_text(json.dumps(data), encoding="utf-8")


def _quarantined(path: Path) -> list[Path]:
    return list(path.parent.glob("config.json.corrupt-*"))


# --------------------------------------------------------------------------- #
# Missing and unreadable files
# --------------------------------------------------------------------------- #

def test_a_missing_file_gives_defaults_and_the_wizard(path):
    config = ConfigManager(str(path))
    assert config.is_first_run()
    assert config.settings.smtp.port == 587
    assert not path.exists()  # nothing is written before the wizard saves


def test_broken_json_without_a_backup_stops(path):
    path.write_text('{\n"first_run_completed": true,', encoding="utf-8")
    before = path.read_bytes()
    with pytest.raises(ConfigFileError) as caught:
        ConfigManager(str(path))
    assert caught.value.line == 2
    assert [caught.value.quarantine] == _quarantined(path)
    assert caught.value.quarantine.read_bytes() == path.read_bytes() == before


def test_broken_json_continues_on_the_backup(path):
    _write(path.with_name("config.json.bak"), {"smtp": {"host": "mail.example"}})
    path.write_text("{broken", encoding="utf-8")
    config = ConfigManager(str(path))
    assert config.settings.smtp.host == "mail.example"
    assert config.damage.line == 1
    assert _quarantined(path) == [config.damage.quarantine]
    assert path.read_text(encoding="utf-8") == "{broken"  # until the next save


def test_a_wrong_typed_backup_is_no_backup(path):
    _write(path.with_name("config.json.bak"), {"smtp": []})
    path.write_text("{broken", encoding="utf-8")
    with pytest.raises(ConfigFileError):
        ConfigManager(str(path))


def test_a_file_with_a_bom_loads_and_loses_the_bom(path):
    """The standalone scripts parse the file themselves, as plain UTF-8."""
    path.write_text('{"smtp": {"host": "mail.example"}}', encoding="utf-8-sig")
    config = ConfigManager(str(path))
    assert config.settings.smtp.host == "mail.example"
    assert config.damage is None and not _quarantined(path)
    assert json.loads(path.read_text(encoding="utf-8"))["smtp"]["host"] == "mail.example"


def test_a_cp1252_file_stops_and_names_the_line(path, caplog):
    path.write_text('{"company":\n\n{"app_title": "Müller"}}', encoding="cp1252")
    with pytest.raises(ConfigFileError) as caught:
        ConfigManager(str(path))
    assert caught.value.line == 3
    assert "0xfc" not in caplog.text


def test_a_file_that_cannot_be_opened_stops_without_a_line(path):
    path.mkdir()  # reading a directory raises OSError
    with pytest.raises(ConfigFileError) as caught:
        ConfigManager(str(path))
    assert caught.value.line is None


@pytest.mark.parametrize("root", [[], None])
def test_a_root_that_is_no_object_is_refused(path, root):
    _write(path, root)
    with pytest.raises(ConfigValueError) as caught:
        ConfigManager(str(path))
    assert caught.value.problems == {"": "section"}
    assert "config.json (expected: section)" in str(caught.value)


# --------------------------------------------------------------------------- #
# Values
# --------------------------------------------------------------------------- #

def test_missing_keys_get_defaults_and_saved_values_win(path):
    _write(path, {"smtp": {"port": 25}, "followup": {"sending_enabled": False}})
    config = ConfigManager(str(path))
    assert config.settings.smtp.port == 25
    assert config.settings.smtp.imap_port == 993
    assert config.settings.followup.sending_enabled is False
    assert config.settings.delivery.backend == "smtp"


def test_wrong_types_stop_and_are_named_without_their_values(path, caplog):
    _write(path, {
        "smtp": {"port": "relay-pw", "silent_bcc": 5.5},
        "campaign": [],
        "test_mode": {"enabled": "relay-pw"},
        "llm": {"timeout": ["relay-pw"], "entries": ["relay-pw"]},
        "wz": {"batch_tier": [], "budget_usd": "relay-pw"},
        "email_filter_0a1b": {},  # would be migrated and saved
    })
    before = path.read_bytes()
    with pytest.raises(ConfigValueError) as caught:
        ConfigManager(str(path))
    assert caught.value.problems == {
        "smtp.port": "integer",
        "campaign": "section",
        "test_mode.enabled": "boolean",
        "llm.entries.0": "section",
        "llm.timeout": "integer",
        "wz.batch_tier": "integer",
        "wz.budget_usd": "number",
    }
    assert "relay-pw" not in "".join(traceback.format_exception(caught.value)) + caplog.text
    assert path.read_bytes() == before
    assert [p.name for p in path.parent.iterdir()] == ["config.json"]


def test_null_means_the_default(path):
    _write(path, {"smtp": {"port": None}, "campaign": None})
    config = ConfigManager(str(path))
    assert config.settings.smtp.port == 587
    assert config.settings.campaign.pdf_count == 2


@pytest.mark.parametrize("data", [{}, {"test_mode": None}, {"test_mode": {"enabled": None}}])
def test_test_mode_is_on_unless_the_file_says_otherwise(path, data):
    _write(path, data)
    config = ConfigManager(str(path))
    assert config.settings.test_mode.enabled is True
    assert resolve_test_mode({}, config) == (True, "")


def test_saved_values_beat_the_new_defaults(path):
    _write(path, {"test_mode": {"enabled": False}, "ui": {"language": "en"}})
    config = ConfigManager(str(path))
    assert config.settings.test_mode.enabled is False
    assert resolve_test_mode({}, config)[0] is False
    assert config.settings.ui.language == "en"


def test_no_saved_language_leaves_the_choice_to_the_os(path):
    _write(path, {"ui": {"theme": "dark"}})
    assert ConfigManager(str(path)).settings.ui.language is None


def test_defaults_are_not_shared_between_instances(path):
    ConfigManager(str(path)).settings.smtp.host = "changed.example"
    assert ConfigManager(str(path)).settings.smtp.host == ""


# --------------------------------------------------------------------------- #
# Saving
# --------------------------------------------------------------------------- #

def test_everything_survives_a_save(path):
    data = {
        "smtp": {"host": "mail.example", "future_key": {"a": [1, 2.5, None]}},
        "email_filters": {"0a1b-2c": {"plz": ["10115"], "require_ceo": True}},
        "unknown_section": {"x": "ä"},
        "active_profile": "Firma",
    }
    _write(path, data)
    config = ConfigManager(str(path))
    config.settings.smtp.port = 465
    assert config.save() is True

    saved = json.loads(path.read_text(encoding="utf-8"))
    assert saved["smtp"]["future_key"] == data["smtp"]["future_key"]
    assert saved["smtp"]["port"] == 465
    for key in ("email_filters", "unknown_section", "active_profile"):
        assert saved[key] == data[key]
    # the previous file is kept
    assert json.loads(path.with_name("config.json.bak").read_text(encoding="utf-8")) == data


def test_a_failed_save_returns_false_and_keeps_the_file(path, caplog):
    _write(path, {"smtp": {"host": "mail.example"}})
    config = ConfigManager(str(path))
    config.settings.smtp.put("future_key", object())  # not JSON
    assert config.save() is False
    assert json.loads(path.read_text(encoding="utf-8")) == {"smtp": {"host": "mail.example"}}
    assert "Could not save" in caplog.text


# --------------------------------------------------------------------------- #
# Changing settings while the app runs
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize("change", [
    lambda settings: setattr(settings.followup, "sending_enabled", False),
    lambda settings: setattr(settings, "followup", {"sending_enabled": False}),
], ids=["setting", "section"])
def test_code_that_holds_a_section_sees_changes(path, change):
    config = ConfigManager(str(path))
    held = config.settings.followup
    change(config.settings)
    config.save()
    assert held.sending_enabled is False
    assert config.settings.followup is held


def test_replacing_a_section_keeps_its_subsections(path):
    settings = ConfigManager(str(path)).settings
    held = settings.contact_forms.sender
    settings.contact_forms = {"sender": {"name": "Max", "own_key": 1}}
    assert settings.contact_forms.sender is held
    assert held.name == "Max" and held.model_extra == {"own_key": 1}
    settings.contact_forms = None
    assert held.name == "" and held.model_extra == {}


@pytest.mark.parametrize("section, name, value", [
    ("smtp", "port", "relay-pw"),
    ("llm", "entries", ["relay-pw"]),
    (None, "smtp", ["relay-pw"]),
    (None, "contact_forms", {"sender": "relay-pw"}),
    (None, "email_filters", {None: {"plz": ["relay-pw"]}}),
])
def test_a_wrong_type_is_refused_and_changes_nothing(path, section, name, value):
    """Saved, it would stop the next start."""
    settings = ConfigManager(str(path)).settings
    before = settings.model_dump()
    with pytest.raises(ValidationError) as caught:
        setattr(getattr(settings, section) if section else settings, name, value)
    assert settings.model_dump() == before
    assert name in str(caught.value) and "relay-pw" not in str(caught.value)


def test_workers_read_while_the_gui_writes(path):
    """A reader gets the old or the new section, never half of one."""
    config = ConfigManager(str(path))
    done = threading.Event()
    torn = []

    def read() -> None:
        while not done.is_set():
            smtp = config.settings.smtp.model_dump()
            if smtp["host"] != smtp["user"]:
                torn.append(smtp)
            config.settings.model_dump()

    with ThreadPoolExecutor(2) as pool:
        readers = [pool.submit(read) for _ in range(2)]
        try:
            for number in range(2000):
                config.settings.smtp = {"host": str(number), "user": str(number)}
                config.settings.email_filters = {**config.settings.email_filters, str(number): {}}
                config.settings.smtp.put(f"own_key_{number % 50}", number)
        finally:
            done.set()
        for reader in readers:
            reader.result()
    assert torn == []


# --------------------------------------------------------------------------- #
# Migrations
# --------------------------------------------------------------------------- #

def test_an_old_file_is_migrated_and_saved_with_a_backup(path):
    old = {
        "smtp": {"username": "login@example.com"},
        "campaign": {"daily_limit": 500},
        "email_filter_0a1b": {"plz": ["10115"]},
    }
    _write(path, old)
    ConfigManager(str(path))

    saved = json.loads(path.read_text(encoding="utf-8"))
    assert saved["smtp"]["user"] == "login@example.com"
    assert "username" not in saved["smtp"]
    assert "daily_limit" not in saved["campaign"]
    assert saved["email_filters"] == {"0a1b": {"plz": ["10115"]}}
    assert json.loads(path.with_name("config.json.bak").read_text(encoding="utf-8")) == old


def test_the_removed_gemini_retry_settings_leave_the_rest_alone(path):
    gemini = {"prompt_file": "prompts/x.txt", "batch_limit": 45, "future_key": [1]}
    _write(path, {"gemini": {**gemini, "max_retries": 7, "retry_delay": "soon"},
                  "smtp": {"host": "mail.example"}})
    assert ReadOnlyConfig(path).settings.gemini.batch_limit == 45
    assert ConfigManager(str(path)).settings.gemini.batch_limit == 45

    saved = json.loads(path.read_text(encoding="utf-8"))
    assert saved["smtp"]["host"] == "mail.example"
    assert {key: saved["gemini"][key] for key in gemini} == gemini
    assert not {"max_retries", "retry_delay"} & saved["gemini"].keys()


def test_a_current_file_is_not_rewritten_on_load(path):
    _write(path, {"smtp": {"host": "mail.example"}})
    before = path.read_bytes()
    ConfigManager(str(path))
    assert path.read_bytes() == before
    assert [p.name for p in path.parent.iterdir()] == ["config.json"]
