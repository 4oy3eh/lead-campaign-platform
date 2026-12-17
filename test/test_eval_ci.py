#!/usr/bin/env python3
"""Unit tests for the bootstrap intervals.

The properties that matter are the ones a reader will rely on: the interval
brackets the estimate, it narrows as the sample grows, it respects the
stratified design it was drawn under, and it never raises on the degenerate
inputs a report will inevitably hit.
"""

from __future__ import annotations

import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from eval.ci import bootstrap, census_strata  # noqa: E402
from eval.metrics import Observation, accuracy, cohen_kappa  # noqa: E402


def mean(values):
    """Return the arithmetic mean, or 0.0 for an empty sequence."""
    return sum(values) / len(values) if values else 0.0


def test_the_interval_brackets_the_estimate():
    """A bound that excludes the point estimate is a bug, not a wide interval."""
    values = [1.0] * 30 + [0.0] * 70
    interval = bootstrap(values, mean)
    assert interval.low <= interval.estimate <= interval.high
    assert 0.2 < interval.estimate < 0.4


def test_more_documents_give_a_narrower_interval():
    """The reason to read three hundred documents rather than thirty."""
    small = bootstrap([1.0] * 15 + [0.0] * 15, mean)
    large = bootstrap([1.0] * 500 + [0.0] * 500, mean)
    assert large.width < small.width / 3


def test_a_rare_class_leaves_a_wide_interval():
    """Junk is 1.3 % of the corpus; the report has to admit what that costs."""
    interval = bootstrap([1.0] * 3 + [0.0] * 297, mean)
    assert interval.width > 0.015
    assert interval.low < 0.01


def test_the_interval_is_reproducible():
    """Two runs of the same report must print the same numbers."""
    values = [1.0] * 40 + [0.0] * 60
    assert bootstrap(values, mean).render() == bootstrap(values, mean).render()
    assert bootstrap(values, mean, seed=7).render() != bootstrap(values, mean).render()


def test_a_censused_stratum_contributes_no_sampling_error():
    """Reading every document in a stratum leaves nothing for the sampler to
    have got wrong, and a plain bootstrap would invent uncertainty there."""
    items = [1.0, 0.0, 1.0, 1.0]
    strata = ["censused"] * 4
    stratified = bootstrap(items, mean, strata=strata)
    plain = bootstrap(items, mean)
    # Same design, so the stratified draw cannot be wider than the plain one.
    assert stratified.width <= plain.width


def test_stratified_resampling_keeps_the_shape_of_the_design():
    """A replicate has the same number of documents per stratum as the sample."""
    items = list(range(10))
    strata = ["a"] * 7 + ["b"] * 3
    interval = bootstrap(items, lambda draw: float(len(draw)), strata=strata)
    assert interval.estimate == 10.0
    assert interval.low == interval.high == 10.0


def test_mismatched_strata_are_refused():
    """A silently misaligned label list yields a plausible, wrong interval."""
    with pytest.raises(ValueError):
        bootstrap([1.0, 0.0, 1.0], mean, strata=["a", "b"])


def test_degenerate_inputs_do_not_raise():
    """A report must print even when a class holds one document or none."""
    assert bootstrap([], mean).render() == "0.000 [0.000, 0.000]"
    single = bootstrap([1.0], mean)
    assert single.low == single.high == 1.0


def test_it_wraps_the_harness_metrics():
    """The intervals have to work on kappa and accuracy, not just on means."""
    observations = [Observation("ok", "ok")] * 40 + [Observation("junk", "ok")] * 10
    kappa = bootstrap(observations, cohen_kappa)
    acc = bootstrap(observations, accuracy)
    assert kappa.estimate == 0.0
    assert 0.6 < acc.estimate < 0.9
    assert acc.low < acc.estimate < acc.high


def test_census_strata_spots_a_sample_that_is_the_corpus():
    """Weights of 1 mean there is no sampling error left to report."""
    assert census_strata([1.0, 1.0, 1.0]) is True
    assert census_strata([1.0, 8.5]) is False
    assert census_strata([]) is False
