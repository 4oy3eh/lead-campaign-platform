#!/usr/bin/env python3
"""Unit tests for the threshold/filter simulation.

The documents are synthetic but the rule under test is the real one: the
simulation replays :mod:`enrichment.site_extractor.assemble` over stored text,
so a test here fails if the extractor's own verdict logic changes underneath it.
That is intentional — the harness is only worth anything while it measures the
shipped filters rather than a copy of them.
"""

from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from enrichment.site_extractor.models import (  # noqa: E402
    STATUS_DEAD,
    STATUS_EMPTY,
    STATUS_JUNK,
    STATUS_OK,
    CompactSiteDoc,
    ExtractConfig,
)
from eval.whatif import (  # noqa: E402
    LabelledDoc,
    Scenario,
    simulate,
    status_under,
)

CONFIG = ExtractConfig()

# A cookie dialog that dominates its document — what the consent detector is for.
CONSENT_TEXT = "\n".join(
    [
        "Einwilligung zur Verarbeitung ihrer Daten",
        "Rechtsgrundlage der Verarbeitung nach DSGVO",
        "Personenbezogene Daten und Aufbewahrungsfrist",
        "Cookies akzeptieren oder ablehnen",
        "Datenschutzerklärung und Pixel-Tag",
        "Externer Medien Einwilligung widerrufen",
    ]
)


def doc(
    website: str, words: int, status: str = STATUS_OK, text: str = ""
) -> CompactSiteDoc:
    """Build a cached document with a given signal score.

    Args:
        website: Cache key.
        words: Signal score, and the length of the generated filler text.
        status: Stored extractor status.
        text: Explicit text; generated filler when omitted.

    Returns:
        The document.
    """
    body = text or " ".join(f"wort{i}" for i in range(words))
    return CompactSiteDoc(
        website=website,
        assembled_text=body,
        signal_score=words,
        status=status,
    )


def labelled(website: str, words: int, real: bool, **kwargs) -> LabelledDoc:
    """Pair a document with a human label.

    Args:
        website: Cache key.
        words: Signal score.
        real: Whether a human called it a real business.
        **kwargs: Passed through to :func:`doc`.

    Returns:
        The labelled document, weighted 10 so a weighted figure is visible.
    """
    answer = "yes" if real else "no"
    return LabelledDoc(
        doc=doc(website, words, **kwargs),
        labels={"is_real_business": answer, "has_classifiable_signal": answer},
        weight=10.0,
    )


def test_status_under_replays_the_shipped_threshold():
    """Baseline replay must reproduce what the extractor would decide today."""
    assert status_under(doc("a.de", 9), CONFIG) == STATUS_OK
    assert status_under(doc("b.de", 3), CONFIG) == STATUS_EMPTY
    assert status_under(doc("c.de", 0, text=" "), CONFIG) == STATUS_EMPTY


def test_a_dead_document_stays_dead():
    """No threshold can revive a site that never answered."""
    assert status_under(doc("d.de", 0, status=STATUS_DEAD), CONFIG) == STATUS_DEAD
    scenario = Scenario(signal_threshold_words=1)
    assert (
        status_under(doc("d.de", 0, status=STATUS_DEAD), CONFIG, scenario)
        == STATUS_DEAD
    )


def test_junk_is_still_junk_above_the_threshold():
    """Junk is checked before length, exactly as judge_status does it."""
    consent = doc("e.de", 30, text=CONSENT_TEXT)
    assert status_under(consent, CONFIG) == STATUS_JUNK


def test_switching_a_detector_off_lets_its_documents_through():
    """What the cookie-wall detector is worth, asked as a simulation."""
    consent = doc("e.de", 30, text=CONSENT_TEXT)
    scenario = Scenario(junk_kinds_off=("consent_banner",))
    assert status_under(consent, CONFIG, scenario) == STATUS_OK


def test_raising_the_threshold_reports_the_trade_it_makes():
    """The headline number: real businesses deleted per junk document removed."""
    cases = [
        labelled("thin-real.de", 6, real=True),
        labelled("thin-junk.de", 6, real=False),
        labelled("fat-real.de", 400, real=True),
    ]
    comparison = simulate(cases, Scenario(signal_threshold_words=8), CONFIG)
    assert comparison.newly_dropped_real == 10.0
    assert comparison.newly_dropped_junk == 10.0
    assert comparison.dropped_examples == ["thin-real.de"]
    assert "signal_threshold_words 5->8" in comparison.scenario


def test_lowering_the_threshold_reports_rescues():
    """The same machinery has to answer the question in the other direction."""
    cases = [
        labelled("tiny-real.de", 3, real=True),
        labelled("tiny-junk.de", 3, real=False),
    ]
    comparison = simulate(cases, Scenario(signal_threshold_words=2), CONFIG)
    assert comparison.newly_kept_real == 10.0
    assert comparison.newly_kept_junk == 10.0
    assert comparison.rescued_examples == ["tiny-real.de"]


def test_baseline_and_scenario_damage_are_both_reported():
    """A trade is only readable next to what it started from."""
    cases = [
        labelled("thin-real.de", 6, real=True),
        labelled("fat-real.de", 400, real=True),
    ]
    comparison = simulate(cases, Scenario(signal_threshold_words=8), CONFIG)
    assert comparison.baseline.real_kept == 20.0
    assert comparison.changed.real_kept == 10.0
    assert comparison.changed.real_deleted == 10.0
    assert comparison.baseline.recall == 1.0
    assert comparison.changed.recall == 0.5


def test_an_unsure_document_counts_as_neither_real_nor_saved():
    """ "unsure" must not be quietly counted as a company the filter rescued."""
    case = LabelledDoc(
        doc=doc("maybe.de", 6),
        labels={"is_real_business": "unsure", "has_classifiable_signal": "no"},
        weight=1.0,
    )
    comparison = simulate([case], Scenario(signal_threshold_words=8), CONFIG)
    assert comparison.newly_dropped_real == 0.0
    assert comparison.newly_dropped_junk == 1.0


def test_an_empty_scenario_changes_nothing():
    """The no-op case has to come out as a no-op, or every delta is suspect."""
    cases = [labelled("a.de", 6, real=True), labelled("b.de", 400, real=True)]
    comparison = simulate(cases, Scenario(), CONFIG)
    assert comparison.newly_dropped_real == 0.0
    assert comparison.newly_kept_real == 0.0
    assert comparison.baseline.real_kept == comparison.changed.real_kept
