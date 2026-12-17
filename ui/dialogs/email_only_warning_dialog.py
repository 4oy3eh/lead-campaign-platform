"""What a plain-mailing campaign will and will not do, shown before it starts.

A firm in e-mail-only mode gives up several things at once — the AI paragraph,
contact forms, and in practice the contact person too, because that is read off
the website. None of it fails loudly: the mail goes out with a blank paragraph
and a neutral salutation. So the one moment where it can still be reconsidered
is the moment the campaign is created, and this dialog owns it.

It reports on THIS run, not on the database: the numbers come from the company
rows already loaded into the campaign, so they describe exactly the letters
about to be written. Counting is a free function
(:func:`summarise_email_only_run`) with no Qt in it, so it can be tested on its
own.

There is deliberately no "do not show again": forgetting that the templates
still mention a website is precisely the mistake this exists to prevent.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Iterable, List, Optional, Sequence

from PyQt6.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QLabel,
    QVBoxLayout,
    QWidget,
)

from shared.i18n import tr
from shared.i18n_keys import K
from shared.person_name import gendered_salutation, is_usable_person_name
from workers.ki_text import uses_ki_token

logger = logging.getLogger(__name__)


@dataclass
class EmailOnlyRunSummary:
    """What is missing from the companies of one plain-mailing run.

    Attributes:
        total: Companies loaded into the campaign.
        no_website: How many have no website — no KI-Text could be generated
            for them even if the placeholder were still in the template, and
            they cannot be enriched later either.
        neutral_salutation: How many will be addressed as "Sehr geehrte Damen
            und Herren" because the contact person or their salutation is
            missing.
        incomplete_address: How many get a letter without a postal address.
            The mail still goes out; the PDF simply carries the company name
            and "z. Hd. der Geschäftsführung".
        ki_templates: Names of templates that still use ``{ki_url_text}``.
        followup_affected: True when ``email_1`` is one of them — follow-ups
            then quote neither the original mail nor its PDF attachments.
    """

    total: int = 0
    no_website: int = 0
    neutral_salutation: int = 0
    incomplete_address: int = 0
    ki_templates: List[str] = field(default_factory=list)
    followup_affected: bool = False


def summarise_email_only_run(
    companies: Sequence[dict],
    templates: Optional[dict] = None,
) -> EmailOnlyRunSummary:
    """Count what the loaded companies lack, and which templates contradict the mode.

    Args:
        companies: The rows the campaign would write to, as loaded from the
            database (``website``, ``ceo_name``, ``ceo_gender``, ``strasse``,
            ``plz``, ``ort``).
        templates: ``{name: text}`` of the profile's text templates. Omitted
            or empty means the template check is skipped.

    Returns:
        A filled :class:`EmailOnlyRunSummary`.
    """
    summary = EmailOnlyRunSummary(total=len(companies))
    for company in companies:
        if not (company.get("website") or "").strip():
            summary.no_website += 1
        named = is_usable_person_name((company.get("ceo_name") or "").strip())
        if not named or gendered_salutation(company.get("ceo_gender")) is None:
            summary.neutral_salutation += 1
        if not all(
            (company.get(field_name) or "").strip()
            for field_name in ("strasse", "plz", "ort")
        ):
            summary.incomplete_address += 1

    for name, text in (templates or {}).items():
        if isinstance(text, str) and uses_ki_token(text):
            summary.ki_templates.append(name)
    summary.ki_templates.sort()
    summary.followup_affected = "email_1" in summary.ki_templates
    return summary


def _lines(summary: EmailOnlyRunSummary) -> Iterable[str]:
    """Yield the body lines of the dialog, in the order they are shown."""
    yield tr(K.email_only.header)
    yield ""
    yield "• " + tr(K.email_only.off_ki)
    yield "• " + tr(K.email_only.off_forms)
    yield "• " + tr(K.email_only.off_website)
    yield ""
    yield tr(K.email_only.counts_header).format(
        n=summary.total
    )
    yield "• " + tr(K.email_only.count_no_website).format(n=summary.no_website)
    yield "• " + tr(K.email_only.count_neutral).format(n=summary.neutral_salutation)
    yield "• " + tr(K.email_only.count_address).format(n=summary.incomplete_address)

    if summary.ki_templates:
        yield ""
        yield "⚠ " + tr(K.email_only.ki_templates).format(tokens="{ki_url_text}", names=", ".join(summary.ki_templates))
    if summary.followup_affected:
        yield ""
        yield "⚠ " + tr(K.email_only.followup_warning)


class EmailOnlyWarningDialog(QDialog):
    """Confirm a plain-mailing campaign, after saying what it gives up."""

    def __init__(
        self,
        summary: EmailOnlyRunSummary,
        parent: Optional[QWidget] = None,
    ) -> None:
        """Build the dialog.

        Args:
            summary: Result of :func:`summarise_email_only_run`.
            parent: Parent widget.
        """
        super().__init__(parent)
        self.setWindowTitle(tr(K.email_only.title))
        self.setMinimumWidth(560)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 12)
        layout.setSpacing(10)

        body = QLabel("\n".join(_lines(summary)))
        body.setWordWrap(True)
        body.setTextInteractionFlags(body.textInteractionFlags())
        layout.addWidget(body)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok
            | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.button(QDialogButtonBox.StandardButton.Ok).setText(
            tr(K.email_only.start_anyway)
        )
        buttons.button(QDialogButtonBox.StandardButton.Cancel).setText(
            tr(K.common.cancel)
        )
        # Cancel is the default: the point of this screen is a second look.
        buttons.button(QDialogButtonBox.StandardButton.Cancel).setDefault(True)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
