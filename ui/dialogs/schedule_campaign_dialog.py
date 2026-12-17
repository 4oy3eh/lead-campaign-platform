"""Confirmation dialog shown before a campaign is created.

Everything a campaign *is* — when it runs, which letter dates it carries, how
many PDFs it attaches — is configured in the Email Campaign tab, where the
choices are visible side by side and can be corrected freely.  This dialog is
the last step before the campaign becomes real: it asks for a name and shows
back what is about to be created, including how many of the loaded companies
another campaign has already reserved.

It deliberately holds no editable date or time field.  When the same value can
be changed in two places, one of them wins silently — which is exactly how the
letter dates used to drift away from what the user had set.
"""

from __future__ import annotations

import logging
from datetime import date
from typing import TYPE_CHECKING

from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QVBoxLayout,
    QWidget,
)

from shared.i18n import get_i18n
from shared.i18n_keys import K
i18n = get_i18n()

if TYPE_CHECKING:
    from controllers.scheduled_campaign_controller import ScheduledCampaignController

logger = logging.getLogger(__name__)


class ScheduleCampaignDialog(QDialog):
    """Name a campaign and confirm what is about to be created.

    Args:
        controller: ScheduledCampaignController, used for the overlap check.
        company_ids: IDs the campaign would reserve.
        summary: What the Email Campaign tab has configured — ``scheduled_date``,
            ``time_start``, ``time_end`` (all strings), ``letter_1_date`` and
            ``letter_2_date`` (``date``), and ``pdf_count`` (int).
        test_mode: Global Test Mode state, displayed read-only.
        instant: True when the campaign starts now rather than on a chosen day.
        parent: Parent widget.
    """

    def __init__(
        self,
        controller: "ScheduledCampaignController",
        company_ids: list[int],
        summary: dict,
        test_mode: bool = False,
        instant: bool = False,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._ctrl = controller
        self._company_ids = company_ids
        self._summary = summary
        self._test_mode = test_mode
        self._instant = instant

        self.setWindowTitle(
            i18n.t(K.schedule_dialog.title_start_now)
            if instant
            else i18n.t(K.schedule_dialog.title_create)
        )
        self.setMinimumWidth(420)
        self._build_ui()

    # -------------------------------------------------------------------------
    # UI construction
    # -------------------------------------------------------------------------

    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)
        form = QFormLayout()
        form.setLabelAlignment(Qt.AlignmentFlag.AlignRight)

        # Campaign name — the only thing this dialog collects.
        self._name_edit = QLineEdit()
        self._name_edit.setPlaceholderText(
            i18n.t(K.schedule_dialog.name_placeholder)
        )
        form.addRow(i18n.t(K.schedule_dialog.label_name), self._name_edit)

        # When it runs
        form.addRow(
            i18n.t(K.schedule_dialog.summary_mode),
            self._value_label(
                i18n.t(K.schedule_dialog.summary_mode_now)
                if self._instant
                else i18n.t(K.schedule_dialog.summary_mode_scheduled)
            ),
        )
        if self._instant:
            hint = QLabel(
                i18n.t(K.schedule_dialog.instant_window_hint)
            )
            hint.setWordWrap(True)
            hint.setStyleSheet("font-size: 11px; color: palette(mid);")
            form.addRow("", hint)
        else:
            form.addRow(
                i18n.t(K.schedule_dialog.label_date),
                self._value_label(self._format_iso_date(self._summary.get("scheduled_date", ""))),
            )
            form.addRow(
                i18n.t(K.schedule_dialog.label_time_window),
                self._value_label(
                    f"{self._summary.get('time_start', '')} – {self._summary.get('time_end', '')}"
                ),
            )

        # Letter dates — only the ones whose PDF is actually attached.
        pdf_count = max(0, min(2, int(self._summary.get("pdf_count", 2))))
        if pdf_count >= 1:
            form.addRow(
                i18n.t(K.campaign.date_1),
                self._value_label(self._format_date(self._summary.get("letter_1_date"))),
            )
        if pdf_count >= 2:
            form.addRow(
                i18n.t(K.campaign.date_2),
                self._value_label(self._format_date(self._summary.get("letter_2_date"))),
            )

        layout.addLayout(form)

        # Run mode — read-only, mirrors the global Test Mode setting.
        # A test run is tagged 'Test' in the Scheduled Campaigns tab and can
        # be fully undone there; a production run cannot.
        mode_label = QLabel(
            i18n.t(K.schedule_dialog.mode_test)
            if self._test_mode
            else i18n.t(K.schedule_dialog.mode_production)
        )
        mode_label.setWordWrap(True)
        mode_label.setStyleSheet(
            "font-weight: bold; color: %s;" % ("#FFA726" if self._test_mode else "#26A69A")
        )
        layout.addWidget(mode_label)

        # How many companies this will actually take.
        self._preview_label = QLabel()
        self._preview_label.setWordWrap(True)
        layout.addWidget(self._preview_label)
        self._update_preview()

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.accepted.connect(self._on_accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    @staticmethod
    def _value_label(text: str) -> QLabel:
        """Return a read-only summary value, selectable so it can be copied."""
        label = QLabel(text)
        label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        return label

    @staticmethod
    def _format_date(value: date | None) -> str:
        """Format a date the German way, or an em dash when it is missing."""
        return value.strftime("%d.%m.%Y") if value else "—"

    @staticmethod
    def _format_iso_date(value: str) -> str:
        """Format an ISO date string the German way, falling back to the input."""
        try:
            return date.fromisoformat(value).strftime("%d.%m.%Y")
        except ValueError:
            return value

    # -------------------------------------------------------------------------
    # Preview
    # -------------------------------------------------------------------------

    def _update_preview(self) -> None:
        """Show how many loaded companies are still free to reserve.

        Read at dialog time rather than passed in: another campaign may have
        reserved some of them since the list was loaded.
        """
        total = len(self._company_ids)
        reserved = self._ctrl.get_reserved_company_ids()
        overlap = len(reserved.intersection(self._company_ids))
        available = total - overlap

        if overlap:
            self._preview_label.setText(
                i18n.t(K.schedule_dialog.preview_overlap, available=available, overlap=overlap)
            )
        else:
            self._preview_label.setText(
                i18n.t(K.schedule_dialog.preview_ok, total=total)
            )

    # -------------------------------------------------------------------------
    # Validation + result
    # -------------------------------------------------------------------------

    def _on_accept(self) -> None:
        """Require a name; everything else was validated before the dialog opened."""
        if not self._name_edit.text().strip():
            QMessageBox.warning(
                self,
                i18n.t(K.schedule_dialog.err_no_name_title),
                i18n.t(K.schedule_dialog.err_no_name_body),
            )
            return
        self.accept()

    def get_name(self) -> str:
        """Return the campaign name (call after exec() == Accepted)."""
        return self._name_edit.text().strip()
