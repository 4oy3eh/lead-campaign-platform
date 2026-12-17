"""ScheduleDetailDialog — per-campaign company list with bulk actions.

Shows all companies attached to a scheduled campaign with their status.
Users can select any subset and release or block them.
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

from shared.delivery_outcome import shown_error
from shared.i18n import get_i18n
from shared.i18n_keys import K
i18n = get_i18n()

if TYPE_CHECKING:
    from controllers.scheduled_campaign_controller import ScheduledCampaignController

logger = logging.getLogger(__name__)

_COL_CHECK = 0
_COL_ID = 1
_COL_NAME = 2
_COL_CITY = 3
_COL_STATUS = 4
_COL_SENT_AT = 5
_COL_ERROR = 6

_STATUS_COLORS = {
    "reserved": "#CCCC55",
    "sent": "#55CC55",
    "failed": "#CC8800",
    "released": "#888888",
    "blocked_by_user": "#CC4444",
}

# Statuses that can be released or blocked by the user.
_ACTIONABLE_STATUSES = {"reserved", "failed", "released"}


class ScheduleDetailDialog(QDialog):
    """Show companies for a campaign and allow bulk unfreeze / block.

    Args:
        controller: ScheduledCampaignController.
        campaign_id: Campaign whose companies to display.
        profile_name: Campaign's profile name (for block label).
        parent: Parent widget.
    """

    def __init__(
        self,
        controller: "ScheduledCampaignController",
        campaign_id: int,
        profile_name: str = "",
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._ctrl = controller
        self._campaign_id = campaign_id
        self._profile_name = profile_name

        campaign = self._ctrl.get_by_id(campaign_id)
        title = campaign.get("name", str(campaign_id)) if campaign else str(campaign_id)
        self.setWindowTitle(
            i18n.t(K.detail_dialog.title, name=title)
        )
        self.setMinimumSize(750, 500)
        self._build_ui()
        self._load()

    # -------------------------------------------------------------------------
    # UI
    # -------------------------------------------------------------------------

    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)

        # ── Summary label ─────────────────────────────────────────────────────
        self._summary_label = QLabel()
        layout.addWidget(self._summary_label)

        # ── Table ─────────────────────────────────────────────────────────────
        self._table = QTableWidget(0, 7)
        self._table.setHorizontalHeaderLabels([
            "",
            "ID",
            i18n.t(K.detail_dialog.col_name),
            i18n.t(K.detail_dialog.col_city),
            i18n.t(K.detail_dialog.col_status),
            i18n.t(K.detail_dialog.col_sent_at),
            i18n.t(K.detail_dialog.col_error),
        ])
        self._table.setColumnWidth(_COL_CHECK, 30)
        self._table.horizontalHeader().setSectionResizeMode(
            _COL_NAME, QHeaderView.ResizeMode.Stretch
        )
        self._table.horizontalHeader().setSectionResizeMode(
            _COL_ERROR, QHeaderView.ResizeMode.Stretch
        )
        self._table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self._table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self._table.verticalHeader().setVisible(False)
        layout.addWidget(self._table)

        # ── Select-all + bulk action bar ──────────────────────────────────────
        action_bar = QHBoxLayout()

        self._select_all_check = QCheckBox(
            i18n.t(K.detail_dialog.select_all)
        )
        self._select_all_check.stateChanged.connect(self._on_select_all)
        action_bar.addWidget(self._select_all_check)

        action_bar.addStretch()

        self._release_btn = QPushButton(
            i18n.t(K.detail_dialog.btn_release)
        )
        self._release_btn.clicked.connect(self._on_release)
        action_bar.addWidget(self._release_btn)

        self._block_btn = QPushButton(
            i18n.t(K.detail_dialog.btn_block)
        )
        self._block_btn.clicked.connect(self._on_block)
        action_bar.addWidget(self._block_btn)

        self._refresh_btn = QPushButton(i18n.t(K.detail_dialog.btn_refresh))
        self._refresh_btn.clicked.connect(self._load)
        action_bar.addWidget(self._refresh_btn)

        layout.addLayout(action_bar)

    # -------------------------------------------------------------------------
    # Data
    # -------------------------------------------------------------------------

    def _load(self) -> None:
        companies = self._ctrl.get_companies(self._campaign_id)
        self._populate(companies)

        total = len(companies)
        sent = sum(1 for c in companies if c.get("status") == "sent")
        reserved = sum(1 for c in companies if c.get("status") == "reserved")
        failed = sum(1 for c in companies if c.get("status") == "failed")
        self._summary_label.setText(
            i18n.t(
                K.detail_dialog.summary,
                total=total,
                reserved=reserved,
                sent=sent,
                failed=failed,
            )
        )

    def _populate(self, companies: list[dict]) -> None:
        self._table.setRowCount(0)
        self._select_all_check.setChecked(False)

        for row_idx, c in enumerate(companies):
            self._table.insertRow(row_idx)
            status = c.get("status", "")

            # Checkbox — disabled for sent/blocked (those can't be actioned).
            chk = QCheckBox()
            if status not in _ACTIONABLE_STATUSES:
                chk.setEnabled(False)
            chk_widget = QWidget()
            chk_layout = QHBoxLayout(chk_widget)
            chk_layout.addWidget(chk)
            chk_layout.setAlignment(Qt.AlignmentFlag.AlignCenter)
            chk_layout.setContentsMargins(0, 0, 0, 0)
            self._table.setCellWidget(row_idx, _COL_CHECK, chk_widget)
            chk_widget.setProperty("checkbox", chk)

            def _item(text: str) -> QTableWidgetItem:
                it = QTableWidgetItem(str(text))
                it.setForeground(QColor(_STATUS_COLORS.get(status, "#CCCCCC")))
                return it

            self._table.setItem(row_idx, _COL_ID, _item(c.get("company_id", "")))
            self._table.setItem(row_idx, _COL_NAME, _item(c.get("company_name", "")))
            self._table.setItem(row_idx, _COL_CITY, _item(c.get("city", "")))
            self._table.setItem(row_idx, _COL_STATUS, _item(status))
            self._table.setItem(row_idx, _COL_SENT_AT, _item(c.get("sent_at", "") or ""))
            self._table.setItem(row_idx, _COL_ERROR, _item(shown_error(c.get("error_message"))))

        self._table.resizeColumnsToContents()
        self._table.horizontalHeader().setSectionResizeMode(
            _COL_NAME, QHeaderView.ResizeMode.Stretch
        )
        self._table.horizontalHeader().setSectionResizeMode(
            _COL_ERROR, QHeaderView.ResizeMode.Stretch
        )

    # -------------------------------------------------------------------------
    # Select-all
    # -------------------------------------------------------------------------

    def _on_select_all(self, state: int) -> None:
        checked = state == Qt.CheckState.Checked.value
        for row in range(self._table.rowCount()):
            w = self._table.cellWidget(row, _COL_CHECK)
            if w:
                chk = w.property("checkbox")
                if chk and chk.isEnabled():
                    chk.setChecked(checked)

    def _selected_company_ids(self) -> list[int]:
        ids: list[int] = []
        for row in range(self._table.rowCount()):
            w = self._table.cellWidget(row, _COL_CHECK)
            if w:
                chk = w.property("checkbox")
                if chk and chk.isEnabled() and chk.isChecked():
                    item = self._table.item(row, _COL_ID)
                    if item:
                        try:
                            ids.append(int(item.text()))
                        except ValueError:
                            pass
        return ids

    # -------------------------------------------------------------------------
    # Bulk actions
    # -------------------------------------------------------------------------

    def _on_release(self) -> None:
        ids = self._selected_company_ids()
        if not ids:
            QMessageBox.information(
                self,
                i18n.t(K.detail_dialog.no_selection_title),
                i18n.t(K.detail_dialog.no_selection_body),
            )
            return
        reply = QMessageBox.question(
            self,
            i18n.t(K.detail_dialog.release_confirm_title),
            i18n.t(K.detail_dialog.release_confirm_body, n=len(ids)),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        )
        if reply == QMessageBox.StandardButton.Yes:
            self._ctrl.release_companies(self._campaign_id, ids)
            self._load()

    def _on_block(self) -> None:
        ids = self._selected_company_ids()
        if not ids:
            QMessageBox.information(
                self,
                i18n.t(K.detail_dialog.no_selection_title),
                i18n.t(K.detail_dialog.no_selection_body),
            )
            return
        reply = QMessageBox.question(
            self,
            i18n.t(K.detail_dialog.block_confirm_title),
            i18n.t(K.detail_dialog.block_confirm_body, n=len(ids), profile=self._profile_name),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        )
        if reply == QMessageBox.StandardButton.Yes:
            self._ctrl.block_companies(self._campaign_id, ids)
            self._load()
