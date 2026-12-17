#!/usr/bin/env python3
"""
Tracking tab with separate Email and Forms sub-tabs.
Data is loaded once and cached in memory; search filters in-place without extra DB queries.
"""

import logging
from datetime import datetime
from typing import Dict, List, Optional

from PyQt6.QtCore import Qt, QTimer, pyqtSignal
from PyQt6.QtWidgets import (
    QApplication, QComboBox, QHBoxLayout, QHeaderView, QLabel, QLineEdit,
    QMessageBox, QPushButton, QTabWidget, QTableWidget, QTableWidgetItem,
    QVBoxLayout, QWidget,
)

from controllers.campaign_controller import CampaignController
from controllers.stats_controller import StatsController
from shared.delivery_outcome import shown_error
from shared.i18n import get_i18n
from shared.i18n_keys import K

logger = logging.getLogger(__name__)

_CHECK_COL = 0
_COMPANY_COL = 1
_EMAIL_COL = 2
_SENT_AT_COL = 3
_STATUS_COL = 4
_ERROR_COL = 5
_REF_COL = 6
_EMAIL_TABLE_COLS = 7

# Status value -> its i18n key; any other value is shown as it is.
_STATUS_KEYS = {
    'sent_1': K.status.sent_1,
    'sent_2': K.status.sent_2,
    'in_process': K.status.in_process,
    'failed': K.status.failed,
    'pending': K.status.pending,
    'replied': K.status.replied,
    'sent': K.status.sent,
    'blocked': K.status.blocked,
}
# The statuses a contact-form row can have that have a translation.
_FORM_STATUSES = ('sent', 'failed', 'pending', 'replied')

# Carries each row's index into _filtered_data on the row's own checkbox item.
# Visual row numbers change the moment the user sorts the table, so a checked
# row must never be mapped back to its record by row number — doing so wrote
# "replied" to whichever company happened to sit at that position after a sort.
# Same role, same reason, as in followup_tab.
_DATA_INDEX_ROLE = Qt.ItemDataRole.UserRole


class TrackingTab(QWidget):
    """Email and forms tracking with in-memory search and manual reply marking."""

    refresh_requested = pyqtSignal()

    def __init__(self, db_manager, config, profile_name: Optional[str] = None):
        super().__init__()
        self.db = db_manager
        self.profile_name = profile_name
        self.stats_controller = StatsController(db_manager, config, profile_name=profile_name or 'default')
        # Status writes (mark as replied); MainWindow's reconnect loop swaps its db.
        self.campaign_controller = CampaignController(db_manager, config)
        self.i18n = get_i18n()

        self.emails_data: List[Dict] = []
        self.forms_data: List[Dict] = []
        self._filtered_data: List[Dict] = []

        self.init_ui()

        QTimer.singleShot(0, self.load_history)

    # ------------------------------------------------------------------
    # UI construction
    # ------------------------------------------------------------------

    def init_ui(self) -> None:
        """Build layout: tab widget with Email and Forms sub-tabs."""
        layout = QVBoxLayout()
        self.tracking_tabs = QTabWidget()
        self.tracking_tabs.addTab(self._create_email_tab(), "")
        self.tracking_tabs.addTab(self._create_forms_tab(), "")
        layout.addWidget(self.tracking_tabs)
        self.setLayout(layout)
        self.retranslate()

    def _create_email_tab(self) -> QWidget:
        """Create the email tracking sub-tab."""
        widget = QWidget()
        layout = QVBoxLayout()

        # --- compact top bar: stats + search + buttons ---
        bar = QHBoxLayout()

        self.email_total_label = QLabel()
        self.email_sent_label = QLabel()
        self.email_failed_label = QLabel()
        self.email_total_label.setStyleSheet("font-weight: bold; font-size: 14px;")
        self.email_sent_label.setStyleSheet("color: green; font-weight: bold;")
        self.email_failed_label.setStyleSheet("color: red; font-weight: bold;")

        bar.addWidget(self.email_total_label)
        bar.addWidget(self.email_sent_label)
        bar.addWidget(self.email_failed_label)
        bar.addStretch()

        self.search_input = QLineEdit()
        self.search_input.setFixedWidth(210)
        self.search_input.setClearButtonEnabled(True)
        bar.addWidget(self.search_input)

        self.status_filter = QComboBox()
        self.status_filter.setFixedWidth(130)
        bar.addWidget(self.status_filter)

        self.mark_replied_btn = QPushButton()
        self.mark_replied_btn.setEnabled(False)
        bar.addWidget(self.mark_replied_btn)

        self.email_refresh_btn = QPushButton()
        bar.addWidget(self.email_refresh_btn)

        layout.addLayout(bar)

        # --- table ---
        self.email_table = QTableWidget()
        self.email_table.setColumnCount(_EMAIL_TABLE_COLS)

        hdr = self.email_table.horizontalHeader()
        hdr.setSectionResizeMode(_CHECK_COL,   QHeaderView.ResizeMode.Fixed)
        hdr.setSectionResizeMode(_COMPANY_COL, QHeaderView.ResizeMode.Stretch)
        hdr.setSectionResizeMode(_EMAIL_COL,   QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(_SENT_AT_COL, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(_STATUS_COL,  QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(_ERROR_COL,   QHeaderView.ResizeMode.Stretch)
        hdr.setSectionResizeMode(_REF_COL,     QHeaderView.ResizeMode.Fixed)
        self.email_table.setColumnWidth(_CHECK_COL, 28)
        self.email_table.setColumnWidth(_REF_COL, 90)

        self.email_table.setAlternatingRowColors(True)
        self.email_table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.email_table.setSortingEnabled(True)

        layout.addWidget(self.email_table)
        widget.setLayout(layout)

        # --- signals ---
        self.email_refresh_btn.clicked.connect(self.load_email_tracking)
        self.mark_replied_btn.clicked.connect(self._on_mark_replied_clicked)
        self.email_table.cellClicked.connect(self._on_email_cell_clicked)
        self.email_table.itemChanged.connect(self._on_checkbox_changed)

        # debounced search
        self._search_timer = QTimer()
        self._search_timer.setSingleShot(True)
        self._search_timer.setInterval(350)
        self._search_timer.timeout.connect(self._apply_search_filter)
        self.search_input.textChanged.connect(self._search_timer.start)

        self.status_filter.currentIndexChanged.connect(self._apply_search_filter)

        return widget

    def _create_forms_tab(self) -> QWidget:
        """Create the forms tracking sub-tab."""
        widget = QWidget()
        layout = QVBoxLayout()

        bar = QHBoxLayout()
        self.forms_total_label = QLabel()
        self.forms_sent_label = QLabel()
        self.forms_failed_label = QLabel()
        self.forms_total_label.setStyleSheet("font-weight: bold; font-size: 14px;")
        self.forms_sent_label.setStyleSheet("color: green; font-weight: bold;")
        self.forms_failed_label.setStyleSheet("color: red; font-weight: bold;")

        bar.addWidget(self.forms_total_label)
        bar.addWidget(self.forms_sent_label)
        bar.addWidget(self.forms_failed_label)
        bar.addStretch()

        self.forms_refresh_btn = QPushButton()
        bar.addWidget(self.forms_refresh_btn)

        layout.addLayout(bar)

        self.forms_table = QTableWidget()
        self.forms_table.setColumnCount(5)

        hdr = self.forms_table.horizontalHeader()
        hdr.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        hdr.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        hdr.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(3, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(4, QHeaderView.ResizeMode.Stretch)

        self.forms_table.setAlternatingRowColors(True)
        self.forms_table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)

        layout.addWidget(self.forms_table)
        widget.setLayout(layout)

        self.forms_refresh_btn.clicked.connect(self.load_forms_tracking)
        return widget

    # ------------------------------------------------------------------
    # i18n
    # ------------------------------------------------------------------

    def retranslate(self) -> None:
        """Update all labels and headers to the current language."""
        i18n = self.i18n

        self.tracking_tabs.setTabText(0, f"📧 Email {i18n.t(K.tracking.title)}")
        self.tracking_tabs.setTabText(1, f"📝 {i18n.t(K.tabs.forms)} {i18n.t(K.tracking.title)}")

        self.email_refresh_btn.setText(f"🔄 {i18n.t(K.common.refresh)}")
        self.mark_replied_btn.setText(f"✅ {i18n.t(K.tracking.mark_replied)}")
        self.search_input.setPlaceholderText(i18n.t(K.tracking.search_placeholder))

        # rebuild status filter preserving current selection
        current_status = self.status_filter.currentData()
        self.status_filter.blockSignals(True)
        self.status_filter.clear()
        self.status_filter.addItem(i18n.t(K.tracking.all_statuses), userData=None)
        for s in ('sent_1', 'sent_2', 'in_process', 'failed', 'blocked'):
            label = i18n.t(_STATUS_KEYS[s]) if s in _STATUS_KEYS else s
            self.status_filter.addItem(label, userData=s)
        idx = self.status_filter.findData(current_status)
        self.status_filter.setCurrentIndex(idx if idx >= 0 else 0)
        self.status_filter.blockSignals(False)

        self.email_table.setHorizontalHeaderLabels([
            "",  # checkbox col — no header text
            i18n.t(K.tracking.company),
            i18n.t(K.tracking.email),
            i18n.t(K.tracking.sent_at),
            i18n.t(K.tracking.status),
            i18n.t(K.tracking.error),
            i18n.t(K.tracking.ref_id),
        ])

        self.forms_refresh_btn.setText(f"🔄 {i18n.t(K.common.refresh)}")
        self.forms_table.setHorizontalHeaderLabels([
            i18n.t(K.tracking.company),
            i18n.t(K.tracking.website),
            i18n.t(K.tracking.sent_at),
            i18n.t(K.tracking.status),
            i18n.t(K.tracking.error),
        ])

        self._rebuild_email_table()
        self._update_forms_ui()

    # ------------------------------------------------------------------
    # Data loading
    # ------------------------------------------------------------------

    def load_email_tracking(self) -> None:
        """Fetch sent emails, cache them, and reset the search field."""
        self.emails_data = self.stats_controller.get_sent_emails()
        self.search_input.clear()           # also triggers filter reset via textChanged
        self._filtered_data = list(self.emails_data)
        self._rebuild_email_table()
        self._update_email_stats()

    def load_forms_tracking(self) -> None:
        """Fetch sent forms, cache them, and rebuild the forms table."""
        self.forms_data = self.stats_controller.get_sent_forms()
        self._update_forms_ui()

    def load_history(self) -> None:
        """Reload both sub-tabs (backward-compatible entry point)."""
        self.load_email_tracking()
        self.load_forms_tracking()

    # ------------------------------------------------------------------
    # Search / filter
    # ------------------------------------------------------------------

    def _apply_search_filter(self) -> None:
        """Filter self.emails_data by search text and status dropdown, then rebuild the table."""
        query = self.search_input.text().strip().lower()
        status_filter = self.status_filter.currentData()  # None = all

        result = []
        for e in self.emails_data:
            if status_filter and e.get('status') != status_filter:
                continue
            if query:
                searchable = ' '.join([
                    str(e.get('company_name', '') or ''),
                    self._format_sent_at(e.get('sent_at')),
                    str(e.get('id', '') or ''),
                ]).lower()
                if query not in searchable:
                    continue
            result.append(e)
        self._filtered_data = result
        self._rebuild_email_table()

    @staticmethod
    def _format_sent_at(sent_at) -> str:
        """Return sent_at as 'DD.MM.YYYY HH:MM' string for display and search."""
        if not sent_at:
            return ''
        if hasattr(sent_at, 'strftime'):
            return sent_at.strftime('%d.%m.%Y %H:%M')
        s = str(sent_at)
        try:
            dt = datetime.fromisoformat(s[:19])
            return dt.strftime('%d.%m.%Y %H:%M')
        except Exception:
            return s

    # ------------------------------------------------------------------
    # Table rendering
    # ------------------------------------------------------------------

    def _update_email_stats(self) -> None:
        """Refresh the stats bar labels from the full (unfiltered) dataset."""
        i18n = self.i18n
        emails = self.emails_data
        total = len(emails)
        sent = sum(1 for e in emails if e.get('status') in ('sent_1', 'sent_2', 'in_process'))
        failed = sum(1 for e in emails if e.get('status') == 'failed')
        self.email_total_label.setText(
            i18n.t(K.tracking.total).format(total=total)
        )
        self.email_sent_label.setText(f"✅ {i18n.t(K.status.sent)}: {sent}")
        self.email_failed_label.setText(f"❌ {i18n.t(K.status.failed)}: {failed}")

    def _update_email_ui(self) -> None:
        """Rebuild stats + table from cached data (no filter reset)."""
        self._filtered_data = list(self.emails_data)
        self._update_email_stats()
        self._rebuild_email_table()

    def _rebuild_email_table(self) -> None:
        """Render self._filtered_data into the email table."""
        i18n = self.i18n
        data = self._filtered_data

        # Block itemChanged while we fill the table to avoid spurious signals
        # Also disable sorting during fill — live re-sorting breaks row indexing
        self.email_table.setSortingEnabled(False)
        self.email_table.blockSignals(True)
        self.email_table.setRowCount(len(data))

        for row, email in enumerate(data):
            # --- checkbox ---
            chk = QTableWidgetItem()
            chk.setFlags(Qt.ItemFlag.ItemIsUserCheckable | Qt.ItemFlag.ItemIsEnabled)
            chk.setCheckState(Qt.CheckState.Unchecked)
            chk.setData(_DATA_INDEX_ROLE, row)
            self.email_table.setItem(row, _CHECK_COL, chk)

            # --- company ---
            self.email_table.setItem(row, _COMPANY_COL,
                QTableWidgetItem(email.get('company_name', 'Unknown') or ''))

            # --- email ---
            self.email_table.setItem(row, _EMAIL_COL,
                QTableWidgetItem(email.get('email_address', '') or ''))

            # --- sent_at ---
            self.email_table.setItem(row, _SENT_AT_COL,
                QTableWidgetItem(self._format_sent_at(email.get('sent_at'))))

            # --- status ---
            status = email.get('status', 'unknown') or 'unknown'
            status_text = i18n.t(_STATUS_KEYS[status]) if status in _STATUS_KEYS else status
            status_item = QTableWidgetItem(status_text)
            if status in ('sent_1', 'sent_2', 'in_process'):
                status_item.setForeground(Qt.GlobalColor.darkGreen)
            elif status == 'failed':
                status_item.setForeground(Qt.GlobalColor.red)
            self.email_table.setItem(row, _STATUS_COL, status_item)

            # --- error ---
            self.email_table.setItem(row, _ERROR_COL,
                QTableWidgetItem(shown_error(email.get('error_message'))))

            # --- ref # ---
            raw_mid = email.get('smtp_message_id', '') or ''
            clean = raw_mid.strip().strip('<>').strip()
            # show only last 8 chars so column stays narrow; full value in tooltip + click-to-copy
            short = ('…' + clean[-8:]) if len(clean) > 8 else clean
            ref_item = QTableWidgetItem(short)
            ref_item.setToolTip(raw_mid)
            self.email_table.setItem(row, _REF_COL, ref_item)

        self.email_table.blockSignals(False)
        self.email_table.setSortingEnabled(True)
        self._update_mark_btn_state()

    # ------------------------------------------------------------------
    # Checkbox state → button enable
    # ------------------------------------------------------------------

    def _on_checkbox_changed(self, item: QTableWidgetItem) -> None:
        """Enable/disable 'Mark as replied' based on whether any row is checked."""
        if item.column() == _CHECK_COL:
            self._update_mark_btn_state()

    def _update_mark_btn_state(self) -> None:
        """Enable the mark-replied button iff at least one checkbox is checked."""
        has_checked = any(
            self.email_table.item(row, _CHECK_COL) is not None
            and self.email_table.item(row, _CHECK_COL).checkState() == Qt.CheckState.Checked
            for row in range(self.email_table.rowCount())
        )
        self.mark_replied_btn.setEnabled(has_checked)

    # ------------------------------------------------------------------
    # Mark as replied
    # ------------------------------------------------------------------

    def _on_mark_replied_clicked(self) -> None:
        """Collect checked rows, confirm, update DB, refresh rows in-place.

        Each checked row is carried as ``(visual_row, data_index)``: the first
        says which row to repaint, the second which record it actually holds.
        The two differ as soon as the table has been sorted.
        """
        checked_rows = []
        for row in range(self.email_table.rowCount()):
            item = self.email_table.item(row, _CHECK_COL)
            if item is None or item.checkState() != Qt.CheckState.Checked:
                continue
            data_index = item.data(_DATA_INDEX_ROLE)
            if data_index is None or not 0 <= data_index < len(self._filtered_data):
                logger.error(
                    "Checked row %d has no usable record index (%r) — skipped",
                    row, data_index,
                )
                continue
            checked_rows.append((row, data_index))
        if not checked_rows:
            return

        i18n = self.i18n
        count = len(checked_rows)
        reply = QMessageBox.question(
            self,
            i18n.t(K.tracking.mark_replied_confirm_title),
            i18n.t(K.tracking.mark_replied_confirm_text).format(count=count),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        )
        if reply != QMessageBox.StandardButton.Yes:
            return

        updated = 0
        for row, data_index in checked_rows:
            email_record = self._filtered_data[data_index]
            email_id = email_record.get('id')
            if email_id is None:
                continue
            try:
                self.campaign_controller.update_email_status(
                    email_id,
                    'in_process',
                    profile_name=self.profile_name,
                )
                # update in-memory caches
                email_record['status'] = 'in_process'
                for orig in self.emails_data:
                    if orig.get('id') == email_id:
                        orig['status'] = 'in_process'
                        break
                # update table cell in-place
                status_text = i18n.t(K.status.in_process)
                status_item = QTableWidgetItem(status_text)
                status_item.setForeground(Qt.GlobalColor.darkGreen)
                self.email_table.setItem(row, _STATUS_COL, status_item)
                # uncheck
                self.email_table.item(row, _CHECK_COL).setCheckState(Qt.CheckState.Unchecked)
                updated += 1
            except Exception as exc:
                logger.error("Failed to mark email %s as replied: %s", email_id, exc)

        self._update_email_stats()
        logger.info("Manually marked %d email(s) as in_process", updated)

    # ------------------------------------------------------------------
    # Forms UI
    # ------------------------------------------------------------------

    def _update_forms_ui(self) -> None:
        """Rebuild the forms stats bar and table rows from cached forms_data."""
        i18n = self.i18n
        forms = self.forms_data

        total = len(forms)
        sent = sum(1 for f in forms if f.get('status') == 'sent')
        failed = sum(1 for f in forms if f.get('status') == 'failed')

        self.forms_total_label.setText(
            i18n.t(K.tracking.total).format(total=total)
        )
        self.forms_sent_label.setText(f"✅ {i18n.t(K.status.sent)}: {sent}")
        self.forms_failed_label.setText(f"❌ {i18n.t(K.status.failed)}: {failed}")

        self.forms_table.setRowCount(len(forms))
        for i, form in enumerate(forms):
            self.forms_table.setItem(i, 0, QTableWidgetItem(form.get('company_name', 'Unknown') or ''))
            self.forms_table.setItem(i, 1, QTableWidgetItem(form.get('website', '') or ''))
            self.forms_table.setItem(i, 2, QTableWidgetItem(self._format_sent_at(form.get('sent_at'))))

            status = form.get('status', 'unknown') or 'unknown'
            status_text = (
                i18n.t(_STATUS_KEYS[status]) if status in _FORM_STATUSES else status
            )
            status_item = QTableWidgetItem(status_text)
            if status == 'sent':
                status_item.setForeground(Qt.GlobalColor.darkGreen)
            elif status == 'failed':
                status_item.setForeground(Qt.GlobalColor.red)
            self.forms_table.setItem(i, 3, status_item)

            self.forms_table.setItem(i, 4, QTableWidgetItem(shown_error(form.get('error_message'))))

    # ------------------------------------------------------------------
    # Cell click — copy Ref #
    # ------------------------------------------------------------------

    def _on_email_cell_clicked(self, row: int, col: int) -> None:
        """Copy Ref # to clipboard when the Ref # column is clicked."""
        if col != _REF_COL:
            return
        item = self.email_table.item(row, _REF_COL)
        if not item:
            return
        ref = item.toolTip() or item.text()
        if not ref:
            return
        QApplication.clipboard().setText(ref)
        original = item.text()
        item.setText(self.i18n.t(K.common.copied))
        QTimer.singleShot(
            1200,
            lambda: item.setText(original) if self.email_table.item(row, _REF_COL) is item else None,
        )
