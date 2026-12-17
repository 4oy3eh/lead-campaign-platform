#!/usr/bin/env python3
"""Simulating a threshold change against documents somebody actually read.

This is the artifact the rest of the harness exists to produce. "Raise
``signal_threshold_words`` from 5 to 8" is currently answerable only by reading
a few dozen documents by hand; here it is answered as *this change deletes N
real companies to remove M junk ones*, in corpus-weighted documents, in a
second.

The rule being simulated is the one that matters downstream: a document reaches
the classifier when its status is ``ok``. Everything else — ``empty``, ``junk``,
``dead`` — is a company that quietly leaves the pipeline.

The baseline is not the status stored in the cache — that was written by older
versions of the extractor and disagrees with today's code on a third of the rows
(see :mod:`eval.replay`). Both sides of every comparison here are replayed, so a
reported delta is always today's filters against today's filters.

**What cannot be simulated from the cache.** Only decisions taken *after* the
text was assembled. ``signal_threshold_words`` and the junk detectors qualify,
because they read the stored ``assembled_text``. ``render_threshold_words`` does
not: it decides whether to re-fetch a page with a browser, so answering it
honestly needs a re-crawl, not a replay.
"""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field

from enrichment.site_extractor.models import (
    STATUS_OK,
    CompactSiteDoc,
    ExtractConfig,
)
from eval.metrics import DamageCase, DamageReport, damage
from eval.replay import current_status

# Label values that count as a real business. "unsure" is deliberately not one
# of them: a document nobody could call real should not be counted as a company
# the filter saved.
_REAL = "yes"


@dataclass(frozen=True)
class LabelledDoc:
    """A cached document next to what a human said about it.

    Attributes:
        doc: The document as the extractor produced it.
        labels: Human (or judge) answers, keyed by task field.
        weight: Corpus weight from the sampler.
    """

    doc: CompactSiteDoc
    labels: dict[str, str]
    weight: float = 1.0

    @property
    def is_real(self) -> bool:
        """Whether the annotator called this a real business."""
        return self.labels.get("is_real_business", "") == _REAL

    @property
    def has_signal(self) -> bool:
        """Whether the annotator found a classifiable trade in the text."""
        return self.labels.get("has_classifiable_signal", "") == _REAL


@dataclass(frozen=True)
class Scenario:
    """One hypothetical extractor configuration.

    Attributes:
        signal_threshold_words: Replacement empty/ok threshold; None keeps the
            baseline value.
        junk_kinds_off: Junk verdicts to switch off, e.g. ``("consent_banner",)``
            to ask what the cookie-wall detector is worth.
        label: Human-readable name used in reports.
    """

    signal_threshold_words: int | None = None
    junk_kinds_off: tuple[str, ...] = ()
    label: str = ""

    def describe(self, baseline: ExtractConfig) -> str:
        """Return a one-line description of the change.

        Args:
            baseline: The config being changed.

        Returns:
            The scenario's label when it has one, else a generated summary.
        """
        if self.label:
            return self.label
        parts = []
        if self.signal_threshold_words is not None:
            parts.append(
                f"signal_threshold_words {baseline.signal_threshold_words}"
                f"->{self.signal_threshold_words}"
            )
        if self.junk_kinds_off:
            parts.append(f"junk detectors off: {', '.join(self.junk_kinds_off)}")
        return "; ".join(parts) or "baseline"


@dataclass
class Comparison:
    """Baseline against scenario, plus who moved between them.

    Attributes:
        scenario: What was simulated.
        baseline: Damage under the current configuration.
        changed: Damage under the scenario.
        newly_dropped_real: Real businesses the change deletes (weighted).
        newly_dropped_junk: Junk the change removes (weighted).
        newly_kept_real: Real businesses the change rescues (weighted).
        newly_kept_junk: Junk the change admits (weighted).
        dropped_examples: Websites of real businesses the change deletes.
        rescued_examples: Websites of real businesses the change rescues.
    """

    scenario: str
    baseline: DamageReport
    changed: DamageReport
    newly_dropped_real: float = 0.0
    newly_dropped_junk: float = 0.0
    newly_kept_real: float = 0.0
    newly_kept_junk: float = 0.0
    dropped_examples: list[str] = field(default_factory=list)
    rescued_examples: list[str] = field(default_factory=list)

    def lines(self) -> list[str]:
        """Render the comparison as printable lines.

        Returns:
            The scenario, the trade it makes, and both damage reports.
        """
        out = [f"scenario: {self.scenario}", "", "trade (corpus-weighted documents):"]
        out.append(
            f"  deletes {self.newly_dropped_real:.1f} real businesses "
            f"to remove {self.newly_dropped_junk:.1f} junk documents"
        )
        if self.newly_kept_real or self.newly_kept_junk:
            out.append(
                f"  rescues {self.newly_kept_real:.1f} real businesses "
                f"and admits {self.newly_kept_junk:.1f} junk documents"
            )
        out.extend(["", "baseline:"])
        out.extend(f"  {line}" for line in self.baseline.lines())
        out.extend(["", "scenario:"])
        out.extend(f"  {line}" for line in self.changed.lines())
        for title, sites in (
            ("newly deleted real businesses", self.dropped_examples),
            ("newly rescued real businesses", self.rescued_examples),
        ):
            if sites:
                out.extend(["", f"{title}: {', '.join(sites)}"])
        return out


def status_under(
    doc: CompactSiteDoc,
    config: ExtractConfig,
    scenario: Scenario | None = None,
) -> str:
    """Recompute a document's status under a hypothetical configuration.

    Args:
        doc: The cached document; its stored ``assembled_text`` is replayed.
        config: The baseline configuration.
        scenario: The change to apply; None replays the baseline.

    Returns:
        One of ``ok`` / ``empty`` / ``junk`` / ``dead``.
    """
    if scenario is None:
        return current_status(doc, config)
    return current_status(
        doc,
        config,
        threshold=scenario.signal_threshold_words,
        junk_kinds_off=scenario.junk_kinds_off,
    )


def simulate(
    cases: Sequence[LabelledDoc],
    scenario: Scenario,
    config: ExtractConfig | None = None,
    max_examples: int = 20,
) -> Comparison:
    """Compare the current configuration with a hypothetical one.

    Args:
        cases: Labelled documents; only those with an ``is_real_business``
            answer contribute.
        scenario: The change to simulate.
        config: The baseline configuration; defaults to the shipped one.
        max_examples: How many moved websites to name in each direction.

    Returns:
        The filled :class:`Comparison`.
    """
    cfg = config or ExtractConfig()
    baseline_cases: list[DamageCase] = []
    changed_cases: list[DamageCase] = []
    comparison = Comparison(
        scenario=scenario.describe(cfg),
        baseline=DamageReport(),
        changed=DamageReport(),
    )

    for case in cases:
        was_kept = status_under(case.doc, cfg) == STATUS_OK
        now_kept = status_under(case.doc, cfg, scenario) == STATUS_OK
        baseline_cases.append(_to_damage_case(case, was_kept))
        changed_cases.append(_to_damage_case(case, now_kept))
        if was_kept != now_kept:
            _record_move(comparison, case, now_kept, max_examples)

    comparison.baseline = damage(baseline_cases, max_examples)
    comparison.changed = damage(changed_cases, max_examples)
    return comparison


def _to_damage_case(case: LabelledDoc, kept: bool) -> DamageCase:
    """Convert a labelled document into a damage case.

    Args:
        case: The labelled document.
        kept: Whether the rule under test keeps it.

    Returns:
        The damage case.
    """
    return DamageCase(
        website=case.doc.website,
        kept=kept,
        is_real=case.is_real,
        has_signal=case.has_signal,
        weight=case.weight,
    )


def _record_move(
    comparison: Comparison,
    case: LabelledDoc,
    now_kept: bool,
    max_examples: int,
) -> None:
    """Add one document that changed side to the comparison.

    Args:
        comparison: The comparison being filled.
        case: The labelled document that moved.
        now_kept: Whether the scenario keeps it.
        max_examples: Cap on named websites per direction.
    """
    if now_kept:
        if case.is_real:
            comparison.newly_kept_real += case.weight
            if len(comparison.rescued_examples) < max_examples:
                comparison.rescued_examples.append(case.doc.website)
        else:
            comparison.newly_kept_junk += case.weight
    elif case.is_real:
        comparison.newly_dropped_real += case.weight
        if len(comparison.dropped_examples) < max_examples:
            comparison.dropped_examples.append(case.doc.website)
    else:
        comparison.newly_dropped_junk += case.weight
