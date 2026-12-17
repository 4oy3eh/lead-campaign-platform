"""RescheduleDialog — pick a new date/time for remaining reserved companies.

Opens after the user clicks "Reschedule" on a timed-out / missed campaign.
Only the still-reserved companies will be moved to the new campaign.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from PyQt6.QtCore import QDate, QTime
from PyQt6.QtWidgets import (
    QDateEdit,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QLabel,
    QMessageBox,
    QTimeEdit,
    QVBoxLayout,
    QWidget,
)

from shared.i18n import get_i18n
from shared.i18n_keys import K
i18n = get_i18n()

if TYPE_CHECKING:
    from controllers.scheduled_campaign_controller import ScheduledCampaignController

logger = logging.getLogger(__name__)


class RescheduleDialog(QDialog):
    """Select new date + time window for the remaining reserved companies.

    Args:
        controller: ScheduledCampaignController.
        campaign_id: Original campaign to reschedule.
        parent: Parent widget.
    """

    def __init__(
        self,
        controller: "ScheduledCampaignController",
        campaign_id: int,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._ctrl = controller
        self._campaign_id = campaign_id

        campaign = self._ctrl.get_by_id(campaign_id)
        self._reserved_count = len(self._ctrl.get_companies(campaign_id, status="reserved"))
        name = campaign.get("name", str(campaign_id)) if campaign else str(campaign_id)

        self.setWindowTitle(
            i18n.t(K.reschedule_dialog.title, name=name)
        )
        self.setMinimumWidth(380)
        self._build_ui()

    # -------------------------------------------------------------------------
    # UI
    # -------------------------------------------------------------------------

    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)

        info = QLabel(
            i18n.t(K.reschedule_dialog.info, n=self._reserved_count)
        )
        info.setWordWrap(True)
        layout.addWidget(info)

        form = QFormLayout()

        self._date_edit = QDateEdit()
        self._date_edit.setCalendarPopup(True)
        self._date_edit.setDisplayFormat("dd.MM.yyyy")
        today = QDate.currentDate()
        self._date_edit.setMinimumDate(today)
        self._date_edit.setDate(today.addDays(1))
        form.addRow(i18n.t(K.reschedule_dialog.label_date), self._date_edit)

        self._time_start = QTimeEdit()
        self._time_start.setDisplayFormat("HH:mm")
        self._time_start.setTime(QTime(9, 0))
        form.addRow(
            i18n.t(K.reschedule_dialog.label_start),
            self._time_start,
        )

        self._time_end = QTimeEdit()
        self._time_end.setDisplayFormat("HH:mm")
        self._time_end.setTime(QTime(17, 0))
        form.addRow(
            i18n.t(K.reschedule_dialog.label_end),
            self._time_end,
        )

        layout.addLayout(form)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.accepted.connect(self._on_accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    # -------------------------------------------------------------------------
    # Validation
    # -------------------------------------------------------------------------

    def _on_accept(self) -> None:
        if self._reserved_count == 0:
            QMessageBox.information(
                self,
                i18n.t(K.reschedule_dialog.no_reserved_title),
                i18n.t(K.reschedule_dialog.no_reserved_body),
            )
            self.reject()
            return

        start = self._time_start.time()
        end = self._time_end.time()
        if start >= end:
            QMessageBox.warning(
                self,
                i18n.t(K.reschedule_dialog.err_time_title),
                i18n.t(K.reschedule_dialog.err_time_body),
            )
            return

        self.accept()

    # -------------------------------------------------------------------------
    # Result accessors
    # -------------------------------------------------------------------------

    def get_values(self) -> dict:
        """Return selected values (call after exec() == Accepted)."""
        qd = self._date_edit.date()
        return {
            "scheduled_date": f"{qd.year():04d}-{qd.month():02d}-{qd.day():02d}",
            "time_start": self._time_start.time().toString("HH:mm"),
            "time_end": self._time_end.time().toString("HH:mm"),
        }
