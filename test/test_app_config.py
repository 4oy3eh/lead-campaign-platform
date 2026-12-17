"""The typed settings: what a section accepts, keeps and shows."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from config_manager import ConfigManager
from shared.app_config import AppConfig, CompanyConfig, ConfigSection, PdfConfig, SmtpConfig
from shared.profile_manager import ProfileManager, ProfileStore

#: Every secret setting, with a value that appears nowhere else in a repr.
SECRETS = {
    "smtp": {"password": "relay-pw", "imap_password": "relay-pw"},
    "database": {"postgres_password": "relay-pw"},
    "llm": {"entries": [{"api_key": "relay-pw"}]},
    "mail": {"imap_password": "relay-pw"},
    "delivery": {"aws_access_key_id": "relay-pw", "aws_secret_access_key": "relay-pw"},
    "unknown_section": {"token": "relay-pw"},
}


def test_no_secret_shows_up_in_repr_or_errors():
    assert "relay-pw" not in repr(AppConfig.model_validate(SECRETS))
    with pytest.raises(ValidationError) as caught:
        AppConfig.model_validate({"smtp": {"port": "relay-pw"}})
    assert "relay-pw" not in str(caught.value) and "smtp.port" in str(caught.value)


def test_unknown_keys_and_values_survive():
    data = {"future": {"a": [1, 2.5, None]}, "smtp": {"future": None}}
    dumped = AppConfig.model_validate(data).model_dump()
    assert dumped["future"] == data["future"]
    assert dumped["smtp"]["future"] is None


def test_unambiguous_spellings_are_converted():
    config = AppConfig.model_validate({
        "smtp": {"port": "465", "password": 12345, "silent_bcc": "a@x.de; b@x.de"},
        "extractor": {"use_playwright": "false"},
    })
    assert config.smtp.port == 465
    assert config.smtp.password == "12345"
    assert config.smtp.silent_bcc == "a@x.de; b@x.de"
    assert config.extractor.use_playwright is False


@pytest.mark.parametrize("tier", ["auto", 2])
def test_the_batch_tier_keeps_its_type(tier):
    assert AppConfig.model_validate({"wz": {"batch_tier": tier}}).wz.batch_tier == tier


def test_assignment_takes_declared_settings_only():
    smtp = SmtpConfig()
    smtp.port = "465"
    smtp.host = None
    assert (smtp.port, smtp.host) == (465, "")
    with pytest.raises(AttributeError):
        smtp.prot = 465
    with pytest.raises(ValidationError):
        smtp.port = "x"


def _undeclared(section: ConfigSection) -> list[str]:
    """Keys a section holds beyond its declared settings, subsections included."""
    found = list(section.model_extra)
    for name in type(section).model_fields:
        value = getattr(section, name)
        for part in value if isinstance(value, list) else [value]:
            if isinstance(part, ConfigSection):
                found += [f"{name}.{key}" for key in _undeclared(part)]
    return found


def test_the_shipped_template_holds_valid_declared_settings():
    template = Path(__file__).parents[1] / "config_template.json"
    config = AppConfig.model_validate(json.loads(template.read_text(encoding="utf-8")))
    assert {"smtp", "database", "gemini"} <= config.model_fields_set
    assert _undeclared(config) == []


def test_an_undeclared_key_in_the_template_is_found():
    data = {"smtp": {"prot": 1}, "llm": {"entries": [{"kye": ""}]}, "typo": {}}
    assert _undeclared(AppConfig.model_validate(data)) == [
        "typo", "smtp.prot", "llm.entries.kye"]


def test_a_wrong_typed_profile_value_never_reaches_the_config(
    tmp_path, monkeypatch, caplog, make_config
):
    """In config.json it would stop the next start."""
    import shared.profile_manager as module

    monkeypatch.setattr(module, "get_app_data_dir", lambda: tmp_path)
    previous_firm = {"smtp": {"port": 2525, "unknown": 1}, "pdf": {"margin_left_mm": 99}}
    manager = ProfileManager.__new__(ProfileManager)
    manager._store = ProfileStore(tmp_path / "profiles")
    manager.config = make_config(previous_firm)
    manager.template_loader = None
    manager._store.write_json("firm", {
        "app_title": None,
        "smtp": {"port": "secret text", "host": "mail.example", "own_key": 1},
        "campaign": {"pdf_count": 0, "delay_between_emails": None},
        "pdf_margins": "secret text",
    })

    shown = manager.apply_profile("firm")

    assert shown["smtp"]["port"] == 587 and shown["smtp"]["host"] == "mail.example"
    assert shown["campaign"]["delay_between_emails"] == 120
    assert shown["pdf_margins"] == PdfConfig().model_dump()
    settings = ConfigManager(manager.config.config_file).settings  # the next start
    assert settings.model_dump() == manager.config.settings.model_dump()
    assert settings.active_profile == "firm"
    assert settings.smtp.port == 587
    assert settings.smtp.host == "mail.example"
    assert settings.smtp.model_extra == {"unknown": 1, "own_key": 1}
    assert settings.campaign.pdf_count == 0
    assert settings.pdf == PdfConfig() and settings.company == CompanyConfig()
    assert "smtp.port" in caplog.text and "pdf_margins" in caplog.text and "secret text" not in caplog.text
