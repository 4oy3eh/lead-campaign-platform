#!/usr/bin/env python3
"""Tests for campaign settings resolution and the letter-date derivation.

Two things used to go wrong here and are pinned down by these tests:

  1. The frozen snapshot carried *global* config values for subject and
     terminlink, and ``build_campaign_run_config`` merged them over the firm's
     own values — so a campaign could go out under another firm's subject, and
     the PDF and the email body could even disagree with each other.
  2. Letter dates were derived from today rather than from the day the campaign
     actually goes out, so scheduling a campaign for tomorrow silently moved
     both letter dates a day forward.

Run:
    python -m pytest test/test_campaign_run_config.py -v
"""

import os
import sys
from datetime import date

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest  # noqa: E402

from config_manager import ConfigReader  # noqa: E402 -- needs the sys.path insert above
from shared.app_config import AppConfig  # noqa: E402 -- same
from shared.campaign_run_config import (  # noqa: E402
    DEFAULT_EMAIL_SUBJECT,
    build_campaign_run_config,
)
from ui.tabs.sending_tab import derive_days_before, derive_letter_date  # noqa: E402


# ============================================================================
# Fakes
# ============================================================================


class FakeProfileManager:
    """Minimal ProfileManager stand-in returning one canned profile."""

    def __init__(self, profile_data: dict) -> None:
        self._data = profile_data

    def get_profile_id(self, name: str) -> str:
        return "11111111-2222-3333-4444-555555555555"

    def load_profile_for_sending(self, name: str) -> dict:
        return self._data

    def get_attachment_paths(self, name: str) -> list:
        return []

    def get_ki_intro_phrase(self, name: str) -> str:
        return self._data.get("ki_intro_phrase", "")


class FakeConfigManager(ConfigReader):
    """The app's settings without a file."""

    def __init__(self, data: dict) -> None:
        self.settings = AppConfig.model_validate(data)


# The global config deliberately carries *different* values from the profile:
# any test that ends up using these is reading global config where it should
# not be.
GLOBAL_CONFIG = {
    "campaign": {
        "email_subject": "GLOBAL subject — must never win",
        "terminlink": "https://global.example/booking",
        "pdf_count": 2,
    },
    "output": {"pdf_directory": "output/pdf"},
    "contact_forms": {},
    "gemini": {"api_key": "global-key"},
}

PROFILE = {
    "smtp": {"host": "mail.example", "port": 587, "from_email": "firm@example"},
    "campaign": {
        "email_subject": "Profile subject",
        "terminlink": "https://firm.example/booking",
        "pdf_count": 2,
    },
    "sender": {},
}

DATES = {"letter_1_date": date(2026, 3, 16), "letter_2_date": date(2026, 3, 23)}


def build(campaign_settings: dict, profile: dict | None = None):
    """Build a run config from the canned profile and global config."""
    return build_campaign_run_config(
        profile_name="Firma",
        profile_manager=FakeProfileManager(profile if profile is not None else PROFILE),
        config_manager=FakeConfigManager(GLOBAL_CONFIG),
        campaign_settings=campaign_settings,
        campaign_dates=DATES,
        send_forms=False,
    )


# ============================================================================
# 1. Subject / terminlink resolution
# ============================================================================


def test_frozen_snapshot_value_wins():
    """A value frozen at schedule time survives a later profile edit."""
    cfg = build({"email_subject": "Frozen subject", "terminlink": "https://frozen.example"})
    assert cfg.email_subject == "Frozen subject"
    assert cfg.terminlink == "https://frozen.example"


def test_profile_wins_when_snapshot_is_empty():
    """An immediate run carries no frozen values and reads the firm profile."""
    cfg = build({})
    assert cfg.email_subject == "Profile subject"
    assert cfg.terminlink == "https://firm.example/booking"


def test_global_config_never_supplies_subject_or_terminlink():
    """Neither value may fall through to global config, even with no profile."""
    cfg = build({}, profile={"smtp": {}, "campaign": {}, "sender": {}})
    assert cfg.email_subject == DEFAULT_EMAIL_SUBJECT
    assert cfg.terminlink == ""
    assert "GLOBAL" not in cfg.email_subject


def test_empty_frozen_terminlink_is_respected():
    """A firm that deliberately sends no booking link keeps it empty."""
    cfg = build({"terminlink": ""})
    assert cfg.terminlink == ""


def test_empty_subject_falls_through():
    """An empty subject means 'unset' — a letter cannot go out without one."""
    cfg = build({"email_subject": ""})
    assert cfg.email_subject == "Profile subject"


# ============================================================================
# 2. The merge-order regression
# ============================================================================


@pytest.mark.parametrize(
    "settings",
    [
        {},
        {"email_subject": "Frozen subject", "terminlink": "https://frozen.example"},
        # An old scheduled row, written before this change: global-sourced
        # subject plus settings keys that no longer exist.
        {
            "email_subject": "GLOBAL subject — must never win",
            "terminlink": "https://global.example/booking",
            "require_ceo": True,
            "template_set": "default",
        },
    ],
)
def test_settings_dict_agrees_with_dataclass_fields(settings):
    """The PDF generator and the email body must read the same values.

    One reads ``campaign_settings``, the other the dataclass fields; when the
    merge put the raw snapshot last, the two could disagree.
    """
    cfg = build(dict(settings))
    assert cfg.campaign_settings["email_subject"] == cfg.email_subject
    assert cfg.campaign_settings["terminlink"] == cfg.terminlink


def test_old_snapshot_shape_still_builds():
    """Rows scheduled before this change must still run after the upgrade."""
    cfg = build(
        {
            "delay_between_emails": 120,
            "letter_1_days_before": 14,
            "letter_2_days_before": 7,
            "pdf_count": 1,
            "require_ceo": True,
            "template_set": "default",
            "test_mode": False,
            "test_email": "",
        }
    )
    assert cfg.campaign_settings["pdf_count"] == 1
    assert cfg.campaign_dates == DATES


# ============================================================================
# 3. Letter-date derivation (the customer-reported bug)
# ============================================================================


def test_letter_date_counts_back_from_the_send_date():
    """Offsets are measured from the send day, not from today."""
    assert derive_letter_date(date(2026, 3, 31), 1) == date(2026, 3, 30)
    assert derive_letter_date(date(2026, 3, 31), 14) == date(2026, 3, 17)


def test_days_and_date_are_inverse():
    """Deriving one from the other round-trips within the spinbox range."""
    send = date(2026, 3, 31)
    for days in (-999, -7, 0, 1, 7, 14, 60, 999):
        assert derive_days_before(send, derive_letter_date(send, days)) == days


def test_days_before_clamps_to_the_spinbox_range():
    """The send day is 0, later days are negative, the ends are clamped."""
    send = date(2026, 3, 31)
    assert derive_days_before(send, date(2026, 3, 31)) == 0
    assert derive_days_before(send, date(2026, 4, 5)) == -5
    assert derive_days_before(send, date(2000, 1, 1)) == 999
    assert derive_days_before(send, date(2100, 1, 1)) == -999


def test_a_derived_date_follows_the_campaign_to_another_day():
    """Moving the campaign by a day moves a date still tied to its offset."""
    today, tomorrow = date(2026, 4, 1), date(2026, 4, 2)
    assert derive_letter_date(today, 2) == date(2026, 3, 30)
    assert derive_letter_date(tomorrow, 2) == date(2026, 3, 31)


def test_a_hand_picked_date_keeps_its_offset_honest():
    """The customer's scenario: the picked date stays, the offset re-reads.

    Letter dates 30.03 and 31.03, entered while today was 01.04, then the
    campaign is planned for 02.04.  The dates the user typed must survive; it
    is the *offsets* that move, from 2 and 1 days to 3 and 2.
    """
    letter_1, letter_2 = date(2026, 3, 30), date(2026, 3, 31)

    assert derive_days_before(date(2026, 4, 1), letter_1) == 2
    assert derive_days_before(date(2026, 4, 1), letter_2) == 1

    assert derive_days_before(date(2026, 4, 2), letter_1) == 3
    assert derive_days_before(date(2026, 4, 2), letter_2) == 2


def test_a_profiles_own_gemini_key_no_longer_replaces_the_apps_keys():
    """Such a key is one more entry of the LLM list, read at start."""
    cfg = build({}, profile={**PROFILE, "gemini_api_key": "AIzaFirmKeySynthetic"})
    assert "AIzaFirmKeySynthetic" not in str(cfg.gemini_config)
