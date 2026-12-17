#!/usr/bin/env python3
"""Unit tests for agreement and corpus-rate metrics.

Synthetic labels throughout, with the textbook kappa example pinned so a future
rewrite of the formula cannot quietly change what the number means. The theme
is the difference between the two families of figure: agreement describes the
raters and stays unweighted, while precision, recall and damage describe the
corpus and must be reweighted.
"""

from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from eval.metrics import (  # noqa: E402
    DamageCase,
    Observation,
    accuracy,
    cohen_kappa,
    confusion_matrix,
    damage,
    field_report,
    per_class,
)


def test_kappa_matches_the_textbook_example():
    """po=0.70, pe=0.50 gives kappa=0.40 — the standard worked example."""
    observations = (
        [Observation("a", "a")] * 20
        + [Observation("b", "b")] * 15
        + [Observation("a", "b")] * 5
        + [Observation("b", "a")] * 10
    )
    assert round(cohen_kappa(observations), 4) == 0.4


def test_kappa_punishes_a_rater_that_always_says_the_majority_class():
    """Raw agreement of 0.95 with no discrimination has to score near zero."""
    observations = [Observation("ok", "ok")] * 95 + [Observation("junk", "ok")] * 5
    assert accuracy(observations) == 0.95
    assert cohen_kappa(observations) == 0.0


def test_kappa_is_one_when_both_raters_used_one_class_and_agreed():
    """Chance agreement is 1.0 there, so the plain formula is 0/0."""
    assert cohen_kappa([Observation("ok", "ok")] * 10) == 1.0


def test_kappa_of_nothing_is_zero():
    """An empty comparison must not raise on the way to a report."""
    assert cohen_kappa([]) == 0.0
    assert accuracy([]) == 0.0


def test_weighting_changes_the_corpus_rate_but_not_the_agreement():
    """The same comparison, read two ways — this is the whole reweighting point."""
    observations = [
        Observation("ok", "ok", weight=100.0),
        Observation("junk", "ok", weight=1.0),
    ]
    assert accuracy(observations) == 0.5
    assert round(accuracy(observations, weighted=True), 4) == 0.9901


def test_per_class_precision_and_recall_are_weighted_by_default():
    """A single oversampled junk document must not sink corpus precision."""
    observations = [
        Observation("ok", "ok", weight=100.0),
        Observation("junk", "ok", weight=1.0),
        Observation("junk", "junk", weight=1.0),
    ]
    classes = per_class(observations)
    assert round(classes["ok"].precision, 4) == 0.9901
    assert classes["junk"].recall == 0.5
    assert classes["junk"].precision == 1.0


def test_f1_is_zero_when_a_class_is_never_predicted():
    """A class the rater never uses scores zero rather than raising."""
    classes = per_class([Observation("junk", "ok")])
    assert classes["junk"].f1 == 0.0
    assert classes["ok"].recall == 0.0


def test_confusion_matrix_counts_pairs():
    """The matrix is the raw material every other figure is derived from."""
    observations = [
        Observation("ok", "ok", 2.0),
        Observation("ok", "empty", 3.0),
    ]
    assert confusion_matrix(observations) == {("ok", "ok"): 2.0, ("ok", "empty"): 3.0}
    assert confusion_matrix(observations, weighted=False) == {
        ("ok", "ok"): 1.0,
        ("ok", "empty"): 1.0,
    }


def test_field_report_carries_both_readings():
    """A report shows the unweighted agreement and the weighted corpus rate."""
    report = field_report(
        "correct_status",
        [Observation("ok", "ok", 10.0), Observation("junk", "ok", 1.0)],
    )
    assert report.n == 2
    assert report.accuracy == 0.5
    assert round(report.weighted_accuracy, 4) == 0.9091
    assert any("correct_status" in line for line in report.lines())


def test_damage_counts_what_a_rule_deletes_and_removes():
    """The report the harness exists to produce, in corpus documents."""
    cases = [
        DamageCase("kept-real.de", kept=True, is_real=True, has_signal=True, weight=50),
        DamageCase("cut-real.de", kept=False, is_real=True, has_signal=True, weight=10),
        DamageCase("cut-thin.de", kept=False, is_real=True, has_signal=False, weight=4),
        DamageCase(
            "cut-junk.de", kept=False, is_real=False, has_signal=False, weight=2
        ),
        DamageCase(
            "kept-junk.de", kept=True, is_real=False, has_signal=False, weight=1
        ),
    ]
    report = damage(cases)
    assert report.real_deleted == 14
    assert report.classifiable_deleted == 10
    assert report.junk_deleted == 2
    assert report.junk_kept == 1
    assert round(report.precision, 4) == 0.9804
    assert round(report.recall, 4) == 0.7812
    assert report.examples == ["cut-real.de", "cut-thin.de"]


def test_damage_examples_are_capped():
    """A report names casualties for reading, not the whole corpus."""
    cases = [
        DamageCase(f"cut{i}.de", kept=False, is_real=True, has_signal=True)
        for i in range(50)
    ]
    assert len(damage(cases, max_examples=5).examples) == 5
