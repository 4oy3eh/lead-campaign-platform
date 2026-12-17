"""FollowupDetailDialog — per-followup firm list with manual removal.

Shows every firm a scheduled followup will email (those still at status
'sent_1', i.e. not yet replied) and lets the user drop any subset so they
won't receive the second email. Removal does not block or release the firm —
it only excludes it from this followup.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from PyQt6.QtCore import Qt
from PyQt6.QtGui import QColor
from PyQt6.QtWidgets import (
    QCheckBox,
    QDialog,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QMessageBox,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from shared.i18n import get_i18n
from shared.i18n_keys import K

i18n = get_i18n()

if TYPE_CHECKING:
    from controllers.scheduled_followup_controller import ScheduledFollowupController

logger = logging.getLogger(__name__)

_COL_CHECK = 0
_COL_COMPANY = 1
_COL_EMAIL = 2
_COL_CEO = 3
_COL_CITY = 4
_COL_DATE = 5
_COL_DAYS = 6
_NUM_COLS = 7

# Followup statuses whose recipient list may still be edited.
_EDITABLE_STATUSES = {"pending", "missed", "failed"}


class FollowupDetailDialog(QDialog):
    """List a followup's firms and allow manual removal before it runs.

    Args:
        controller:  ScheduledFollowupController.
        followup_id: Followup whose firms to display.
        parent:      Parent widget.
    """

    def __init__(
        self,
        controller: "ScheduledFollowupController",
        followup_id: int,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._ctrl = controller
        self._followup_id = followup_id
        self._companies: list[dict] = []

        followup = self._ctrl.get_by_id(followup_id) or {}
        self._editable = followup.get("status") in _EDITABLE_STATUSES

        self.setWindowTitle(
            i18n.t(K.followup_detail.title, id=followup_id)
        )
        self.setMinimumSize(720, 480)
        self._build_ui()
        self._load()

    # -------------------------------------------------------------------------
    # UI
    # -------------------------------------------------------------------------

    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)

        self._summary_label = QLabel()
        layout.addWidget(self._summary_label)

        self._table = QTableWidget(0, _NUM_COLS)
        self._table.setHorizontalHeaderLabels([
            "",
            i18n.t(K.followup_detail.col_company),
            i18n.t(K.followup_detail.col_email),
            i18n.t(K.followup_detail.col_ceo),
            i18n.t(K.followup_detail.col_city),
            i18n.t(K.followup_detail.col_sent_at),
            i18n.t(K.followup_detail.col_days),
        ])
        self._table.setColumnWidth(_COL_CHECK, 30)
        self._table.horizontalHeader().setSectionResizeMode(
            _COL_COMPANY, QHeaderView.ResizeMode.Stretch
        )
        self._table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self._table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self._table.verticalHeader().setVisible(False)
        layout.addWidget(self._table)

        action_bar = QHBoxLayout()

        self._select_all_check = QCheckBox(
            i18n.t(K.followup_detail.select_all)
        )
        self._select_all_check.stateChanged.connect(self._on_select_all)
        action_bar.addWidget(self._select_all_check)

        action_bar.addStretch()

        self._remove_btn = QPushButton(
            i18n.t(K.followup_detail.btn_remove)
        )
        self._remove_btn.clicked.connect(self._on_remove)
        self._remove_btn.setEnabled(self._editable)
        action_bar.addWidget(self._remove_btn)

        self._refresh_btn = QPushButton(
            i18n.t(K.followup_detail.btn_refresh)
        )
        self._refresh_btn.clicked.connect(self._load)
        action_bar.addWidget(self._refresh_btn)

        close_btn = QPushButton(i18n.t(K.common.close))
        close_btn.clicked.connect(self.accept)
        action_bar.addWidget(close_btn)

        layout.addLayout(action_bar)

        if not self._editable:
            note = QLabel(
                i18n.t(K.followup_detail.readonly_note)
            )
            note.setStyleSheet("color: #888; font-size: 11px;")
            layout.addWidget(note)

    # -------------------------------------------------------------------------
    # Data
    # -------------------------------------------------------------------------

    def _load(self) -> None:
        self._companies = self._ctrl.get_companies(self._followup_id)
        self._populate(self._companies)
        self._summary_label.setText(
            i18n.t(K.followup_detail.summary, total=len(self._companies))
        )

    def _populate(self, companies: list[dict]) -> None:
        self._table.setRowCount(0)
        self._select_all_check.blockSignals(True)
        self._select_all_check.setChecked(False)
        self._select_all_check.blockSignals(False)

        for row_idx, c in enumerate(companies):
            self._table.insertRow(row_idx)

            chk = QCheckBox()
            chk.setEnabled(self._editable)
            chk_widget = QWidget()
            chk_layout = QHBoxLayout(chk_widget)
            chk_layout.addWidget(chk)
            chk_layout.setAlignment(Qt.AlignmentFlag.AlignCenter)
            chk_layout.setContentsMargins(0, 0, 0, 0)
            self._table.setCellWidget(row_idx, _COL_CHECK, chk_widget)
            chk_widget.setProperty("checkbox", chk)

            days = int(c.get("days_passed", 0) or 0)
            days_item = QTableWidgetItem(str(days))
            days_item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            if days >= 14:
                days_item.setBackground(QColor(255, 200, 200))
            elif days >= 10:
                days_item.setBackground(QColor(255, 235, 150))

            self._table.setItem(
                row_idx, _COL_COMPANY, QTableWidgetItem(c.get("company_name", "") or "")
            )
            self._table.setItem(
                row_idx, _COL_EMAIL, QTableWidgetItem(c.get("email", "") or "")
            )
            self._table.setItem(
                row_idx, _COL_CEO, QTableWidgetItem(c.get("ceo_name", "") or "")
            )
            self._table.setItem(
                row_idx, _COL_CITY, QTableWidgetItem(c.get("city", "") or "")
            )
            self._table.setItem(
                row_idx, _COL_DATE, QTableWidgetItem(self._fmt_date(c.get("sent_at")))
            )
            self._table.setItem(row_idx, _COL_DAYS, days_item)

        self._table.resizeColumnsToContents()
        self._table.horizontalHeader().setSectionResizeMode(
            _COL_COMPANY, QHeaderView.ResizeMode.Stretch
        )

    # -------------------------------------------------------------------------
    # Selection
    # -------------------------------------------------------------------------

    def _on_select_all(self, state: int) -> None:
        checked = state == Qt.CheckState.Checked.value
        for row in range(self._table.rowCount()):
            w = self._table.cellWidget(row, _COL_CHECK)
            if w:
                chk = w.property("checkbox")
                if chk and chk.isEnabled():
                    chk.setChecked(checked)

    def _selected_email_sent_ids(self) -> list[int]:
        ids: list[int] = []
        for row in range(self._table.rowCount()):
            w = self._table.cellWidget(row, _COL_CHECK)
            if not w:
                continue
            chk = w.property("checkbox")
            if chk and chk.isChecked() and row < len(self._companies):
                esid = self._companies[row].get("email_sent_id")
                if esid is not None:
                    ids.append(int(esid))
        return ids

    # -------------------------------------------------------------------------
    # Remove
    # -------------------------------------------------------------------------

    def _on_remove(self) -> None:
        ids = self._selected_email_sent_ids()
        if not ids:
            QMessageBox.information(
                self,
                i18n.t(K.followup_detail.no_selection_title),
                i18n.t(K.followup_detail.no_selection_body),
            )
            return
        reply = QMessageBox.question(
            self,
            i18n.t(K.followup_detail.remove_confirm_title),
            i18n.t(K.followup_detail.remove_confirm_body, n=len(ids)),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        )
        if reply != QMessageBox.StandardButton.Yes:
            return
        try:
            removed = self._ctrl.remove_companies(self._followup_id, ids)
            logger.info(f"Followup #{self._followup_id}: removed {removed} firm(s)")
        except Exception as exc:
            logger.error(f"Failed to remove firms from followup: {exc}")
            QMessageBox.critical(self, i18n.t(K.common.error), str(exc))
            return
        self._load()

    # -------------------------------------------------------------------------
    # Helpers
    # -------------------------------------------------------------------------

    @staticmethod
    def _fmt_date(sent_at) -> str:
        """Format a sent_at value as DD.MM.YYYY."""
        if not sent_at:
            return ""
        if hasattr(sent_at, "strftime"):
            return sent_at.strftime("%d.%m.%Y")
        try:
            from datetime import datetime as _dt

            return _dt.fromisoformat(str(sent_at)).strftime("%d.%m.%Y")
        except (ValueError, TypeError):
            return str(sent_at)[:10]
