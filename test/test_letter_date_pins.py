#!/usr/bin/env python3
"""Tests for the letter dates of the Email Campaign tab surviving a restart.

Customer report (04.09.2026): letter 1 was set to 30.03 and letter 2 to 31.03,
and the next morning the tab showed 31.03 and 01.04. Only the day offsets
(``letter_1_days_before``) were ever persisted, and they are measured from
today, so a date entered by hand came back one day later per calendar day. The
run itself was never affected — a campaign freezes the dates it was created
with — but the form the user reads did drift, which is what these tests pin
down.

The tab is driven for real (QDateEdit, spinboxes, signals) with "today" frozen,
because the bug lives in exactly that interaction.

Run:
    python -m pytest test/test_letter_date_pins.py -v
"""

import os
import sys
from datetime import date, datetime

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest  # noqa: E402

# PyQt6 requires a QApplication before any widget is created.
from PyQt6.QtWidgets import QApplication  # noqa: E402

_app = QApplication.instance() or QApplication(sys.argv)

from PyQt6.QtCore import QDate  # noqa: E402

import ui.tabs.sending_tab as sending_tab  # noqa: E402
from config_manager import ConfigManager  # noqa: E402
from shared.app_config import CampaignConfig  # noqa: E402
from ui.tabs.sending_tab import SendingTab, usable_pin  # noqa: E402


@pytest.fixture
def at_day(monkeypatch):
    """Freeze the tab's notion of today, the value letter dates hang off."""

    def _set(day: date) -> None:
        class _FrozenDateTime(datetime):
            @classmethod
            def now(cls, tz=None):
                return datetime(day.year, day.month, day.day, 12, 0)

        monkeypatch.setattr(sending_tab, "datetime", _FrozenDateTime)

    return _set


@pytest.fixture
def open_tab(make_config):
    """Build a SendingTab over a synthetic config; returns (tab, config)."""

    def _open(offsets=(14, 7), pins=(None, None)):
        config = make_config(
            {
                "campaign": {
                    "letter_1_days_before": offsets[0],
                    "letter_2_days_before": offsets[1],
                    "letter_1_date": pins[0],
                    "letter_2_date": pins[1],
                }
            }
        )
        return SendingTab(config), config

    return _open


def _saved_campaign(config: ConfigManager) -> CampaignConfig:
    """The campaign settings as the next start reads them."""
    return ConfigManager(config.config_file).settings.campaign


def _shown(tab: SendingTab, index: int) -> date:
    """Read a letter date picker as a plain date."""
    edit = tab.letter1_date_edit if index == 1 else tab.letter2_date_edit
    qd = edit.date()
    return date(qd.year(), qd.month(), qd.day())


# ============================================================================
# The report itself
# ============================================================================


def test_without_a_pin_the_date_walks_with_the_calendar(at_day, open_tab):
    """Guards the diagnosis: a date derived from the offset is today-relative."""
    at_day(date(2026, 4, 10))
    assert _shown(open_tab()[0], 1) == date(2026, 3, 27)

    at_day(date(2026, 4, 11))
    assert _shown(open_tab()[0], 1) == date(2026, 3, 28)


def test_a_hand_picked_date_reads_the_same_the_next_morning(at_day, open_tab):
    """30.03 entered on the 10th is still 30.03 on the 11th."""
    at_day(date(2026, 4, 10))
    tab, _ = open_tab()
    tab.letter1_date_edit.setDate(QDate(2026, 3, 30))
    tab.letter2_date_edit.setDate(QDate(2026, 3, 31))
    pins = tab.letter_date_pins()

    assert pins == {"letter_1_date": "2026-03-30", "letter_2_date": "2026-03-31"}

    at_day(date(2026, 4, 11))
    tomorrow, _ = open_tab(pins=(pins["letter_1_date"], pins["letter_2_date"]))

    assert _shown(tomorrow, 1) == date(2026, 3, 30)
    assert _shown(tomorrow, 2) == date(2026, 3, 31)


def test_a_restored_pin_re_reads_its_offset(at_day, open_tab):
    """The spinbox has to agree with the date, or the next edit fights it."""
    at_day(date(2026, 4, 11))
    tab, _ = open_tab(offsets=(14, 7), pins=("2026-03-30", None))

    assert tab.letter1_days_spin.value() == 12  # 11.04 − 30.03
    assert tab.letter2_days_spin.value() == 7   # untouched, still rolling


# ============================================================================
# What is stored, and when
# ============================================================================


def test_a_row_following_its_spinbox_stores_no_pin(at_day, open_tab):
    """Only a hand-picked date is the user's answer worth keeping."""
    at_day(date(2026, 4, 10))
    tab, _ = open_tab()

    assert tab.letter_date_pins() == {"letter_1_date": None, "letter_2_date": None}


def test_handing_a_date_back_to_the_spinbox_clears_the_pin(at_day, open_tab):
    """Editing the offset means "follow the send date again"."""
    at_day(date(2026, 4, 10))
    tab, _ = open_tab()
    tab.letter1_date_edit.setDate(QDate(2026, 3, 30))
    assert tab.letter_date_pins()["letter_1_date"] == "2026-03-30"

    tab.letter1_days_spin.setValue(20)

    assert tab.letter_date_pins()["letter_1_date"] is None
    assert _shown(tab, 1) == date(2026, 3, 21)


def test_persist_letter_date_pins_writes_config_and_emits(at_day, open_tab):
    """The launch path uses this; the profile is written from the signal."""
    at_day(date(2026, 4, 10))
    tab, config = open_tab()
    tab.letter1_date_edit.setDate(QDate(2026, 3, 30))

    emitted: list = []
    tab.settings_saved.connect(emitted.append)
    tab.persist_letter_date_pins()

    assert _saved_campaign(config).letter_1_date == "2026-03-30"
    assert emitted == [{"letter_1_date": "2026-03-30", "letter_2_date": None}]


def test_save_settings_carries_the_pins_alongside_the_offsets(at_day, open_tab):
    """Pressing Save must not store an offset while dropping the date."""
    at_day(date(2026, 4, 10))
    tab, config = open_tab()
    tab.letter1_date_edit.setDate(QDate(2026, 3, 30))

    emitted: list = []
    tab.settings_saved.connect(emitted.append)
    tab._on_save_settings()

    assert _saved_campaign(config).letter_1_date == "2026-03-30"
    assert _saved_campaign(config).letter_1_days_before == 11
    assert emitted[0]["letter_1_date"] == "2026-03-30"
    assert emitted[0]["letter_1_days_before"] == 11


def test_a_profile_switch_restores_that_firms_own_pin(at_day, open_tab):
    """Each firm keeps its own dates; the previous firm's must not carry over."""
    at_day(date(2026, 4, 11))
    tab, _ = open_tab()
    tab.letter1_date_edit.setDate(QDate(2026, 4, 1))

    tab.load_campaign_settings(
        {"letter_1_days_before": 20, "letter_1_date": "2026-03-30"}
    )

    assert _shown(tab, 1) == date(2026, 3, 30)

    # A firm with no pin of its own goes back to following its offset.
    tab.load_campaign_settings({"letter_1_days_before": 20})

    assert _shown(tab, 1) == date(2026, 3, 22)


def test_a_pin_after_the_send_date_is_kept_as_a_negative_offset(at_day, open_tab):
    """The customer may date a letter after the send day; nothing clamps it."""
    at_day(date(2026, 4, 10))
    tab, _ = open_tab(pins=("2026-04-13", None))

    assert _shown(tab, 1) == date(2026, 4, 13)
    assert tab.letter1_days_spin.value() == -3
    assert tab.letter_date_pins()["letter_1_date"] == "2026-04-13"


def test_a_negative_offset_dates_the_letter_after_the_send_date(at_day, open_tab):
    """Typing -3 into the spinbox moves the picker three days past today."""
    at_day(date(2026, 4, 10))
    tab, _ = open_tab()

    tab.letter1_days_spin.setValue(-3)

    assert _shown(tab, 1) == date(2026, 4, 13)


def test_a_pin_on_the_send_date_is_kept_as_offset_zero(at_day, open_tab):
    """A letter posted the same day the e-mail goes out is a valid choice."""
    at_day(date(2026, 4, 10))
    tab, _ = open_tab(pins=("2026-04-10", None))

    assert _shown(tab, 1) == date(2026, 4, 10)
    assert tab.letter1_days_spin.value() == 0
    assert tab.letter_date_pins()["letter_1_date"] == "2026-04-10"


# ============================================================================
# usable_pin — the rule both the tab and the forms-only run apply
# ============================================================================


@pytest.mark.parametrize(
    "raw, expected",
    [
        ("2026-03-30", date(2026, 3, 30)),
        (date(2026, 3, 30), date(2026, 3, 30)),
        ("  2026-03-30  ", date(2026, 3, 30)),
        ("2026-04-11", date(2026, 4, 11)),  # any future day is accepted too
        ("30.03.2026", None),               # not ISO
        ("", None),
        (None, None),
    ],
)
def test_usable_pin(raw, expected):
    assert usable_pin(raw) == expected
