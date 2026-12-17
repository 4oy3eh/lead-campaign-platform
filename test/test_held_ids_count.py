#!/usr/bin/env python3
"""The filter count must promise exactly what the Load button returns.

Reported case: the label said "1417 Unternehmen", Load with a limit of 1500
returned 1412. Load leaves out companies reserved by a scheduled campaign or
held by a running one; the label did not, so five companies vanished between
the two numbers with nothing on screen to explain it.

Reserved and locked IDs are deliberately handled differently, and the count
has to follow both paths: reserved IDs enter the engine as a rule — so the
dedup rules may pick a duplicate in their place — while locked IDs come off
the result afterwards and take nobody's place.

Run:
    python -m pytest test/test_held_ids_count.py -v
"""

import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest  # noqa: E402

# PyQt6 requires a QApplication before any widget is created.
from PyQt6.QtWidgets import QApplication  # noqa: E402

_app = QApplication.instance() or QApplication(sys.argv)

from database.filter_engine import EngineParams, FilterEngine  # noqa: E402
from test.test_filter_engine_parity import FakeDB, _make_records  # noqa: E402
from ui.widgets.campaign_filter_widget import CampaignFilterWidget  # noqa: E402

PROFILE = "profile-x"
NONE: frozenset[int] = frozenset()


@pytest.fixture
def engine():
    engine = FilterEngine()
    engine.load(FakeDB(_make_records(7), {}, {}), PROFILE)
    assert engine.is_loaded
    return engine


@pytest.fixture
def widget(engine):
    widget = CampaignFilterWidget()
    widget.set_mode("email", PROFILE)
    widget.set_engine(engine)
    return widget


def _label_count(widget: CampaignFilterWidget) -> int:
    match = re.match(r"(\d+)", widget._count_label.text())
    assert match, widget._count_label.text()
    return int(match.group(1))


def _loadable(widget, engine, reserved=NONE, locked=NONE) -> int:
    """Mirror MainWindow.on_email_load_requested: rule first, lock after."""
    params = EngineParams.from_filter_widget(
        widget.get_filters(), campaign_type="email", profile_id=PROFILE
    )
    params.reserved_ids = reserved
    engine.recompute_all(params)
    return len([i for i in engine.get_included() if i not in locked])


def test_reserved_companies_leave_the_count_as_they_leave_the_load(widget, engine):
    before = _label_count(widget)
    reserved = frozenset(engine.get_included()[:5])

    widget.set_held_ids_provider(lambda: (reserved, NONE))

    assert _label_count(widget) < before
    assert _label_count(widget) == _loadable(widget, engine, reserved=reserved)
    assert "−" in widget._count_label.text()


def test_locked_companies_come_off_exactly(widget, engine):
    """A running campaign's company must not let its duplicate through."""
    before = _label_count(widget)
    locked = frozenset(engine.get_included()[:5])

    widget.set_held_ids_provider(lambda: (NONE, locked))

    assert _label_count(widget) == before - 5
    assert _label_count(widget) == _loadable(widget, engine, locked=locked)
    assert "−5" in widget._count_label.text()


def test_held_ids_the_filters_already_drop_do_not_shrink_the_count(widget, engine):
    """A held company without an email was never going to load anyway."""
    before = _label_count(widget)
    included = set(engine.get_included())
    already_out = frozenset(cid for cid in _make_records(7) if cid not in included)
    assert already_out

    widget.set_held_ids_provider(lambda: (already_out, already_out))

    assert _label_count(widget) == before
    assert "−" not in widget._count_label.text()


def test_no_held_companies_adds_no_suffix(widget):
    widget.set_held_ids_provider(lambda: (NONE, NONE))

    assert "−" not in widget._count_label.text()


def test_an_unreadable_provider_still_shows_a_count(widget):
    before = _label_count(widget)

    def broken() -> tuple[frozenset[int], frozenset[int]]:
        raise ConnectionError("database gone")

    widget.set_held_ids_provider(broken)

    assert _label_count(widget) == before


def test_count_included_matches_the_included_list(engine):
    engine.recompute_all(EngineParams(campaign_type="email", profile_id=PROFILE))
    included = engine.get_included()
    probe = included[:7] + [cid for cid in _make_records(7) if cid not in set(included)][:4]

    assert engine.count_included(probe) == 7
    assert engine.count_included([10**12]) == 0
    assert engine.count_included([]) == 0
