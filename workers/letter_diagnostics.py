#!/usr/bin/env python3
"""Defect reporting for generated letters — the shared channel every stage writes to.

Letter generation runs in stages that used to know nothing about each other:
resources were resolved in ``PDFConfig.__post_init__``, the recipient block was
built in ``PDFGenerator``, lines were fitted in ``address_block``, and the pages
were merged with the blank letterhead at the very end. Each stage logged its own
troubles and carried on, so a letter could go out with no letterhead, with the
recipient's city silently dropped, or with a literal ``{firma}`` on the page —
and the first anyone knew of it was the printed result.

Every stage now records what it finds into one :class:`LetterReport`. The report
travels with the letter, and :func:`workers.pdf_generator.generate_pdf_letters`
raises :class:`LetterDefect` when it holds anything blocking, so the mail is
never sent with a broken attachment. ``EmailWorker`` turns that into a failed
row with the reason in it, visible in the campaign log and the Dashboard's
failed-items table.

Severity is a decision, not a mood:

* :attr:`Severity.ERROR` — the recipient would receive something wrong. Block.
* :attr:`Severity.WARNING` — the letter is correct but degraded (a name that had
  to be shortened). Send, record it.
* :attr:`Severity.INFO` — worth seeing when diagnosing, never a problem.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from enum import IntEnum
from typing import List, Optional

logger = logging.getLogger(__name__)


class Severity(IntEnum):
    """How badly a finding affects the letter that would be sent."""

    INFO = 10
    WARNING = 20
    ERROR = 30

    def __str__(self) -> str:  # pragma: no cover - display only
        return self.name


@dataclass(frozen=True)
class LetterIssue:
    """One finding about a letter being generated.

    Attributes:
        code: Stable identifier, e.g. ``"blank_1_missing"``. Meant for grepping
            logs and for tests; never shown alone.
        severity: See :class:`Severity`.
        message: One sentence a non-programmer can act on.
        detail: Optional extra context (a path, the offending text).
    """

    code: str
    severity: Severity
    message: str
    detail: str = ""

    def __str__(self) -> str:
        base = f"[{self.severity}] {self.message}"
        return f"{base} ({self.detail})" if self.detail else base


@dataclass
class LetterReport:
    """Everything the stages found while building one letter.

    Attributes:
        company: Name of the company the letter is for, for log lines.
        issues: Findings, in the order they were recorded.
    """

    company: str = ""
    issues: List[LetterIssue] = field(default_factory=list)

    def add(
        self,
        code: str,
        severity: Severity,
        message: str,
        detail: str = "",
    ) -> None:
        """Record a finding and log it at a matching level.

        Args:
            code: Stable identifier for the finding.
            severity: See :class:`Severity`.
            message: One sentence a non-programmer can act on.
            detail: Optional extra context.
        """
        issue = LetterIssue(code, severity, message, detail)
        if issue in self.issues:
            # Both letters of a pair share one report and hit the same faults;
            # the reader wants the fault once, not once per page.
            return
        self.issues.append(issue)
        where = f"[{self.company}] " if self.company else ""
        if severity >= Severity.ERROR:
            logger.error(f"{where}{issue}")
        elif severity >= Severity.WARNING:
            logger.warning(f"{where}{issue}")
        else:
            logger.info(f"{where}{issue}")

    def error(self, code: str, message: str, detail: str = "") -> None:
        """Record a blocking finding — the letter must not be sent."""
        self.add(code, Severity.ERROR, message, detail)

    def warn(self, code: str, message: str, detail: str = "") -> None:
        """Record a degraded-but-sendable finding."""
        self.add(code, Severity.WARNING, message, detail)

    def info(self, code: str, message: str, detail: str = "") -> None:
        """Record a finding that is only interesting while diagnosing."""
        self.add(code, Severity.INFO, message, detail)

    def extend(self, other: "LetterReport") -> None:
        """Absorb the findings of a sub-stage's report."""
        self.issues.extend(other.issues)

    @property
    def blocking(self) -> List[LetterIssue]:
        """Findings that must stop the send."""
        return [i for i in self.issues if i.severity >= Severity.ERROR]

    @property
    def warnings(self) -> List[LetterIssue]:
        """Findings worth recording that do not stop the send."""
        return [i for i in self.issues if i.severity == Severity.WARNING]

    @property
    def ok(self) -> bool:
        """True when nothing blocking was found."""
        return not self.blocking

    def has(self, code: str) -> bool:
        """True when *code* was recorded at any severity."""
        return any(i.code == code for i in self.issues)

    def summary(self, limit: int = 4) -> str:
        """Return a one-paragraph account of the blocking findings.

        Written to be read in the campaign log and stored in the failed-row
        ``error_message``, so it names the fault and where to fix it.

        Args:
            limit: Most findings to name before summarising the rest.

        Returns:
            Empty string when nothing is blocking.
        """
        blocking = self.blocking
        if not blocking:
            return ""
        head = f"Letter not generated for {self.company or 'this company'}: "
        shown = "; ".join(
            f"{i.message}{f' ({i.detail})' if i.detail else ''}"
            for i in blocking[:limit]
        )
        rest = len(blocking) - limit
        if rest > 0:
            shown += f"; and {rest} more"
        return head + shown


#: Findings about the profile's letterhead, not about one firm: no letter of the
#: profile can be built until it is fixed.
PROFILE_DEFECTS = frozenset({"blank_1_missing", "blank_1_unreadable", "blank_has_own_address"})


class LetterDefect(Exception):
    """Raised instead of returning a letter that must not be sent.

    Carries the whole :class:`LetterReport` so a caller can log every finding,
    not only the sentence in ``str(exc)``.

    Args:
        report: The report whose blocking findings caused the refusal.
    """

    def __init__(self, report: LetterReport) -> None:
        self.report = report
        super().__init__(report.summary() or "Letter generation failed")

    @property
    def about_the_profile(self) -> bool:
        """True when no letter of this profile can be built (:data:`PROFILE_DEFECTS`)."""
        return any(issue.code in PROFILE_DEFECTS for issue in self.report.blocking)


def new_report(company_data: Optional[dict] = None) -> LetterReport:
    """Start a report for the letter of *company_data*.

    Args:
        company_data: The company dict the letter is built from; only its
            display name is used.

    Returns:
        An empty report labelled with the company name.
    """
    name = ""
    if company_data:
        name = str(company_data.get("firma") or company_data.get("name") or "")
    return LetterReport(company=name)
