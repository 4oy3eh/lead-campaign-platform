#!/usr/bin/env python3
"""Confidence intervals, so a number cannot pretend to be more certain than it is.

Every figure this harness prints comes from a few hundred documents, and some of
the classes inside them are single digits: today's junk population is 17
documents out of 1,300. A precision of 0.98 or a kappa of 0.71 read off such a
sample is a point estimate with a wide, invisible band around it, and the whole
purpose of the harness — deciding whether a filter change is worth making — is
exactly the kind of decision that band changes.

The interval is a **bootstrap**: resample the documents with replacement, redo
the calculation, take the middle 95 % of the answers. Chosen over the closed-form
standard errors (Fleiss for kappa, Horvitz-Thompson for weighted rates) because
one implementation covers every statistic here including the weighted ones, and
because the alternative is a scipy/statsmodels dependency for a developer tool.

Resampling is **stratified when the design was**: documents are redrawn within
their own stratum, which is what keeps a census stratum from wandering. A
stratum the sampler read exhaustively contributes no sampling error, and a
plain bootstrap would invent some.
"""
from __future__ import annotations

import random
from collections import defaultdict
from collections.abc import Callable, Sequence
from dataclasses import dataclass

DEFAULT_RESAMPLES = 2_000
DEFAULT_SEED = 20260822


@dataclass(frozen=True)
class Interval:
    """A point estimate with its uncertainty.

    Attributes:
        estimate: The statistic computed on the sample as drawn.
        low: Lower bound of the interval.
        high: Upper bound of the interval.
        level: Coverage, e.g. 0.95.
    """

    estimate: float
    low: float
    high: float
    level: float = 0.95

    @property
    def width(self) -> float:
        """How wide the interval is — the number that decides if it is usable."""
        return self.high - self.low

    def render(self, digits: int = 3) -> str:
        """Format as ``0.712 [0.548, 0.845]``.

        Args:
            digits: Decimal places.

        Returns:
            The formatted interval.
        """
        return (
            f"{self.estimate:.{digits}f} "
            f"[{self.low:.{digits}f}, {self.high:.{digits}f}]"
        )


def bootstrap(
    items: Sequence,
    statistic: Callable[[Sequence], float],
    strata: Sequence[str] | None = None,
    resamples: int = DEFAULT_RESAMPLES,
    seed: int = DEFAULT_SEED,
    level: float = 0.95,
) -> Interval:
    """Return *statistic* with a percentile bootstrap interval.

    Args:
        items: The observations the statistic is computed over.
        statistic: Callable taking a sequence of items and returning a number.
        strata: Stratum name per item, in the same order; None resamples the
            whole sample at once.
        resamples: How many bootstrap replicates to draw. 2,000 puts the Monte
            Carlo error on a 95 % bound well below the sampling error it is
            measuring, and costs milliseconds at this size.
        seed: Fixes the replicates, so a report is reproducible.
        level: Coverage.

    Returns:
        The interval. Degenerate inputs (nothing to resample) return a zero-width
        interval around the estimate rather than raising, because a report must
        still print.
    """
    estimate = statistic(items) if items else 0.0
    if len(items) < 2:
        return Interval(estimate, estimate, estimate, level)

    rng = random.Random(seed)
    draw = _stratified_draw(items, strata) if strata else _plain_draw(items)
    replicates = sorted(statistic(draw(rng)) for _ in range(resamples))
    tail = (1.0 - level) / 2.0
    low = replicates[max(0, int(tail * len(replicates)) - 1)]
    high = replicates[min(len(replicates) - 1, int((1.0 - tail) * len(replicates)))]
    return Interval(estimate, low, high, level)


def _plain_draw(items: Sequence) -> Callable[[random.Random], list]:
    """Return a function drawing one bootstrap replicate of *items*.

    Args:
        items: The observations.

    Returns:
        Callable taking a random source and returning a resample.
    """

    def draw(rng: random.Random) -> list:
        return [items[rng.randrange(len(items))] for _ in items]

    return draw


def _stratified_draw(
    items: Sequence,
    strata: Sequence[str],
) -> Callable[[random.Random], list]:
    """Return a function drawing a replicate within each stratum.

    Args:
        items: The observations.
        strata: Stratum name per item, in the same order.

    Returns:
        Callable taking a random source and returning a resample of the same
        shape as the original design.

    Raises:
        ValueError: When the two sequences are of different lengths — silently
            mismatching them would produce a plausible-looking wrong interval.
    """
    if len(items) != len(strata):
        raise ValueError(
            f"{len(items)} items but {len(strata)} strata labels; "
            "the interval would be computed against the wrong design"
        )
    grouped: dict[str, list] = defaultdict(list)
    for item, name in zip(items, strata):
        grouped[name].append(item)
    groups = [members for _, members in sorted(grouped.items())]

    def draw(rng: random.Random) -> list:
        picked: list = []
        for members in groups:
            picked.extend(members[rng.randrange(len(members))] for _ in members)
        return picked

    return draw


def census_strata(weights: Sequence[float]) -> bool:
    """Report whether every document stands only for itself.

    Args:
        weights: Sampling weights.

    Returns:
        True when every weight is 1 — the sample *is* the corpus, so the only
        uncertainty left is the annotator's, not the sampler's.
    """
    return bool(weights) and all(abs(weight - 1.0) < 1e-9 for weight in weights)
