#!/usr/bin/env python3
"""Turning labels into numbers, with the sampling bias taken back out.

Two kinds of number live here and they must not be confused:

* **agreement** — how often two label sources say the same thing (Cohen's
  kappa, accuracy, the confusion matrix). Computed on the sample as drawn,
  unweighted: it is a property of the two raters, not of the corpus.
* **corpus rates** — precision, recall, and how many real companies a filter
  deletes. These are statements *about the corpus*, so every document is
  multiplied by its sampling weight (:mod:`eval.sampler`). Skipping that step
  is not a rounding error: junk is oversampled by two orders of magnitude here,
  and unweighted precision would report the sample's junk rate as the corpus's.

Pure functions over small dataclasses — no I/O, no Gemini, no database.
"""
from __future__ import annotations

from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass, field


@dataclass(frozen=True)
class Observation:
    """One document seen by two label sources.

    Attributes:
        gold: The reference answer (usually the human label).
        pred: The answer being scored (the judge, or the machine's own status).
        weight: How many corpus documents this one stands for.
    """

    gold: str
    pred: str
    weight: float = 1.0


@dataclass(frozen=True)
class ClassMetrics:
    """Precision, recall and F1 for one class.

    Attributes:
        label: The class these numbers describe.
        support: Weighted count of documents whose gold answer is *label*.
        predicted: Weighted count of documents predicted *label*.
        precision: Share of predictions of *label* that were right.
        recall: Share of *label* documents that were found.
        f1: Harmonic mean of the two.
    """

    label: str
    support: float
    predicted: float
    precision: float
    recall: float
    f1: float


@dataclass
class FieldReport:
    """Everything measured about one label field.

    Attributes:
        field: Field name, e.g. ``correct_status``.
        n: Number of documents compared.
        kappa: Cohen's kappa, unweighted.
        accuracy: Raw agreement, unweighted.
        weighted_accuracy: Agreement after reweighting to corpus priors.
        classes: Per-class metrics, weighted, keyed by class.
        confusion: ``(gold, pred)`` to weighted count.
    """

    field: str
    n: int
    kappa: float
    accuracy: float
    weighted_accuracy: float
    classes: dict[str, ClassMetrics] = field(default_factory=dict)
    confusion: dict[tuple[str, str], float] = field(default_factory=dict)

    def lines(self) -> list[str]:
        """Render the report as printable lines.

        Returns:
            One header line, then one line per class.
        """
        out = [
            f"{self.field}: n={self.n} kappa={self.kappa:.3f} "
            f"acc={self.accuracy:.3f} acc_weighted={self.weighted_accuracy:.3f}"
        ]
        for name in sorted(self.classes):
            metrics = self.classes[name]
            out.append(
                f"    {name:<20} P={metrics.precision:.3f} "
                f"R={metrics.recall:.3f} F1={metrics.f1:.3f} "
                f"support={metrics.support:.1f}"
            )
        return out


def confusion_matrix(
    observations: Sequence[Observation],
    weighted: bool = True,
) -> dict[tuple[str, str], float]:
    """Count (gold, pred) pairs.

    Args:
        observations: The compared documents.
        weighted: Multiply each document by its sampling weight.

    Returns:
        Mapping of ``(gold, pred)`` to count.
    """
    counts: dict[tuple[str, str], float] = defaultdict(float)
    for item in observations:
        counts[(item.gold, item.pred)] += item.weight if weighted else 1.0
    return dict(counts)


def accuracy(observations: Sequence[Observation], weighted: bool = False) -> float:
    """Return the share of documents the two sources agree on.

    Args:
        observations: The compared documents.
        weighted: Multiply each document by its sampling weight.

    Returns:
        Agreement in ``[0, 1]``; 0.0 for an empty input.
    """
    total = sum((item.weight if weighted else 1.0) for item in observations)
    if not total:
        return 0.0
    agreed = sum(
        (item.weight if weighted else 1.0)
        for item in observations
        if item.gold == item.pred
    )
    return agreed / total


def cohen_kappa(observations: Sequence[Observation]) -> float:
    """Return Cohen's kappa for two label sources.

    Chance-corrected on purpose: on a corpus that is 99 % one class, raw
    agreement of 0.98 means the rater said "ok" every time, and kappa is what
    says so — it lands near zero for exactly that behaviour.

    Args:
        observations: The compared documents. Unweighted: kappa describes the
            two raters, and the sample is what they actually rated.

    Returns:
        Kappa in ``[-1, 1]``. Returns 1.0 when both sources used a single class
        and agreed throughout (chance agreement is 1.0 there, so the usual
        formula is 0/0), and 0.0 for an empty input.
    """
    total = len(observations)
    if not total:
        return 0.0
    observed = accuracy(observations)
    gold_marginal: dict[str, int] = defaultdict(int)
    pred_marginal: dict[str, int] = defaultdict(int)
    for item in observations:
        gold_marginal[item.gold] += 1
        pred_marginal[item.pred] += 1
    expected = sum(
        gold_marginal[label] * pred_marginal.get(label, 0) for label in gold_marginal
    ) / (total * total)
    if expected >= 1.0:
        return 1.0 if observed >= 1.0 else 0.0
    return (observed - expected) / (1.0 - expected)


def per_class(
    observations: Sequence[Observation],
    weighted: bool = True,
) -> dict[str, ClassMetrics]:
    """Compute precision, recall and F1 for every class present.

    Args:
        observations: The compared documents.
        weighted: Multiply each document by its sampling weight, which turns
            sample counts into corpus rates.

    Returns:
        Class name to :class:`ClassMetrics`, covering every class that appears
        as either a gold or a predicted answer.
    """
    matrix = confusion_matrix(observations, weighted=weighted)
    labels = {gold for gold, _ in matrix} | {pred for _, pred in matrix}
    results: dict[str, ClassMetrics] = {}
    for label in sorted(labels):
        hit = matrix.get((label, label), 0.0)
        support = sum(count for (gold, _), count in matrix.items() if gold == label)
        predicted = sum(count for (_, pred), count in matrix.items() if pred == label)
        precision = hit / predicted if predicted else 0.0
        recall = hit / support if support else 0.0
        denominator = precision + recall
        results[label] = ClassMetrics(
            label=label,
            support=support,
            predicted=predicted,
            precision=precision,
            recall=recall,
            f1=(2 * precision * recall / denominator) if denominator else 0.0,
        )
    return results


def field_report(name: str, observations: Sequence[Observation]) -> FieldReport:
    """Bundle every measurement for one label field.

    Args:
        name: Field name.
        observations: The compared documents.

    Returns:
        The filled report.
    """
    return FieldReport(
        field=name,
        n=len(observations),
        kappa=cohen_kappa(observations),
        accuracy=accuracy(observations),
        weighted_accuracy=accuracy(observations, weighted=True),
        classes=per_class(observations),
        confusion=confusion_matrix(observations),
    )


@dataclass(frozen=True)
class DamageCase:
    """One document under a keep/drop rule, with what it truly was.

    Attributes:
        website: Which document, so a report can name the casualties.
        kept: Whether the rule keeps the document.
        is_real: Whether a human said it is a real business.
        has_signal: Whether a human said it says what the business does.
        weight: Corpus weight.
    """

    website: str
    kept: bool
    is_real: bool
    has_signal: bool
    weight: float = 1.0


@dataclass
class DamageReport:
    """What a keep/drop rule costs and buys, in corpus documents.

    Every figure is weighted, i.e. an estimate for the whole corpus rather than
    a count within the sample.

    Attributes:
        real_deleted: Real businesses the rule drops. The number this harness
            exists to produce.
        real_kept: Real businesses the rule keeps.
        junk_deleted: Non-businesses the rule drops — what it buys.
        junk_kept: Non-businesses the rule lets through.
        classifiable_deleted: Dropped documents that a human said carry enough
            to place the company in a taxonomy. Tracked separately because it,
            not "real", is the loss a classifier actually feels.
        examples: Websites of dropped real businesses, for reading.
    """

    real_deleted: float = 0.0
    real_kept: float = 0.0
    junk_deleted: float = 0.0
    junk_kept: float = 0.0
    classifiable_deleted: float = 0.0
    examples: list[str] = field(default_factory=list)

    @property
    def precision(self) -> float:
        """Share of kept documents that are real businesses."""
        kept = self.real_kept + self.junk_kept
        return self.real_kept / kept if kept else 0.0

    @property
    def recall(self) -> float:
        """Share of real businesses that survive the rule."""
        real = self.real_kept + self.real_deleted
        return self.real_kept / real if real else 0.0

    def lines(self) -> list[str]:
        """Render the report as printable lines.

        Returns:
            One line per figure, weighted to corpus scale.
        """
        return [
            f"kept:    {self.real_kept:8.1f} real  {self.junk_kept:8.1f} junk",
            f"dropped: {self.real_deleted:8.1f} real  {self.junk_deleted:8.1f} junk",
            f"         of the dropped real ones, {self.classifiable_deleted:.1f} "
            f"carried a classifiable trade",
            f"precision={self.precision:.4f}  recall={self.recall:.4f}",
        ]


def damage(cases: Sequence[DamageCase], max_examples: int = 20) -> DamageReport:
    """Weigh what a keep/drop rule deletes against what it removes.

    Args:
        cases: One per labelled document.
        max_examples: How many dropped real businesses to name.

    Returns:
        The filled report.
    """
    report = DamageReport()
    for case in cases:
        if case.is_real:
            if case.kept:
                report.real_kept += case.weight
            else:
                report.real_deleted += case.weight
                if case.has_signal:
                    report.classifiable_deleted += case.weight
                if len(report.examples) < max_examples:
                    report.examples.append(case.website)
        elif case.kept:
            report.junk_kept += case.weight
        else:
            report.junk_deleted += case.weight
    return report
