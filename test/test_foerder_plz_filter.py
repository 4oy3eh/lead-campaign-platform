#!/usr/bin/env python3
"""Tests for the "80 % subsidy area" PLZ preset in the campaign filter.

A campaign that targets the 80 % Fördergebiet does not need all ~1500
postal codes typed in one by one: the checkbox under the PLZ field fills
the list from ``shared.foerder_plz`` — the same reference dataset the
DB-Tools enricher already loads.

The tick is deliberately not stored as a flag of its own: it is derived from
the field, so it can never claim a filter the campaign will not actually run
with. These tests hold that equivalence in place.

Run:
    python -m pytest test/test_foerder_plz_filter.py -v
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest  # noqa: E402

# PyQt6 requires a QApplication before any widget is created.
from PyQt6.QtWidgets import QApplication  # noqa: E402

_app = QApplication.instance() or QApplication(sys.argv)

from shared.foerder_plz import FOERDER_PLZ_80, foerder_plz_80_text  # noqa: E402
from ui.widgets.campaign_filter_widget import CampaignFilterWidget  # noqa: E402


@pytest.fixture
def widget():
    """A bare filter widget — no DB, no engine, which the preset does not need."""
    return CampaignFilterWidget()


def test_the_preset_fills_every_subsidy_postal_code(widget):
    widget._plz_foerder.setChecked(True)

    assert widget._plz.text() == foerder_plz_80_text()
    assert widget.get_filters()["filter_plz_list"] == list(FOERDER_PLZ_80)
    assert len(FOERDER_PLZ_80) == 1482


def test_switching_the_preset_off_puts_back_the_hand_typed_codes(widget):
    widget._plz.setText("10115, 20095")
    widget._plz_foerder.setChecked(True)
    assert widget._plz.text() == foerder_plz_80_text()

    widget._plz_foerder.setChecked(False)

    assert widget._plz.text() == "10115, 20095"
    assert widget.get_filters()["filter_plz_list"] == ["10115", "20095"]


def test_editing_the_list_by_hand_unticks_the_box(widget):
    """A tick that outlived its list would promise a filter nobody applied."""
    widget._plz_foerder.setChecked(True)
    assert widget._plz_foerder.isChecked()

    widget._plz.setText("10115")

    assert not widget._plz_foerder.isChecked()
    assert widget.get_filters()["filter_plz_list"] == ["10115"]


def test_restoring_the_full_list_by_hand_ticks_the_box_again(widget):
    """The tick states a fact about the field, so it follows the field both ways."""
    widget._plz.setText(foerder_plz_80_text())

    assert widget._plz_foerder.isChecked()


def test_the_preset_survives_a_saved_session(widget):
    """The saved state carries the codes, so the tick comes back with them."""
    widget._plz.setText("10115")
    widget._plz_foerder.setChecked(True)
    state = widget.get_state()

    restored = CampaignFilterWidget()
    restored.set_state(state)

    assert restored._plz_foerder.isChecked()
    assert restored.get_filters()["filter_plz_list"] == list(FOERDER_PLZ_80)

    # …and the codes typed before the preset are still what it falls back to.
    restored._plz_foerder.setChecked(False)
    assert restored._plz.text() == "10115"


def test_an_empty_field_leaves_the_box_unticked(widget):
    assert not widget._plz_foerder.isChecked()
    assert widget.get_filters()["filter_plz_list"] == []


def test_the_label_names_the_number_of_codes(widget):
    assert str(len(FOERDER_PLZ_80)) in widget._plz_foerder.text()
