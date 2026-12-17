#!/usr/bin/env python3
"""Followup Tab — manual followup with per-row selection.

Features:
- Check IMAP for replies (updates status to 'in_process')
- Load companies ready for followup (status='sent_1', N days passed)
- Checkbox per row — select which companies to act on
- "Send Selected Now" — immediately sends to checked rows via FollowupSendWorker
- "Schedule Selected…" — opens date picker, creates scheduled_followup record
"""

from __future__ import annotations

import logging
from datetime import date, timedelta

from PyQt6.QtCore import Qt, pyqtSignal
from PyQt6.QtGui import QColor
from PyQt6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QDateEdit,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from controllers.campaign_controller import CampaignController
from shared.i18n import get_i18n
from shared.i18n_keys import K
from shared.profile_manager import ProfileUnreadable
from ui.widgets.no_scroll_spinbox import NoScrollSpinBox
from ui.widgets.settings_group import save_settings
from ui.theme import ThemeManager
from workers.followup_worker import FollowupSendWorker
from workers.reply_check_worker import ReplyCheckWorker
from workers.worker_base import wait_and_release

logger = logging.getLogger(__name__)

_COL_CHECK = 0
_COL_COMPANY = 1
_COL_EMAIL = 2
_COL_CEO = 3
_COL_DAYS = 4
_COL_DATE = 5
_COL_STATUS = 6
_NUM_COLS = 7

# Item data role on the company cell holding the row's index into
# companies_data. Visual row numbers change when the user sorts the table,
# so selection must never be mapped back by row number.
_DATA_INDEX_ROLE = Qt.ItemDataRole.UserRole


class FollowupTab(QWidget):
    """Followup management tab with per-row selection.

    Args:
        db_manager:          Database manager instance.
        config:              The app's ConfigManager; the followup brake is read from
            it on every Send.
        smtp_config:         SMTP configuration.
        campaign_settings:   Campaign settings.
        pdf_dir:             PDF directory path.
        profile_name:        Active profile UUID for per-profile DB tables.
        followup_controller: Optional ScheduledFollowupController for scheduling.

    Attributes:
        profile_display_name: Human-readable name of the active profile
            (set by MainWindow alongside profile_name). Used for display
            fields such as scheduled_followups.profile_name.
    """

    status_changed = pyqtSignal(str)
    worker_started = pyqtSignal(object, int, str)
    worker_stopped = pyqtSignal(str)

    def __init__(
        self,
        db_manager,
        config,
        smtp_config: dict,
        campaign_settings: dict,
        pdf_dir: str,
        profile_name: str | None = None,
        followup_controller=None,
    ) -> None:
        super().__init__()
        self.i18n = get_i18n()
        self.db = db_manager
        self.config = config
        self.smtp_config = smtp_config
        self.campaign_settings = campaign_settings
        self.pdf_dir = pdf_dir
        self.profile_name = profile_name
        #: Where this profile's replies are read from (shared.reply_mailbox),
        #: or None when no mailbox can be opened. Resolved once by MainWindow
        #: and pushed down, so both buttons gate on the same answer.
        self.mailbox = None
        #: Returns the mailbox groups a check should cover. Supplied by
        #: MainWindow, which owns the profile manager; called in the worker
        #: thread, never here.
        self.reply_groups = lambda: []
        self.profile_display_name: str | None = None
        self._followup_ctrl = followup_controller

        self.campaign_controller = CampaignController(db_manager, config)

        self.imap_worker = None
        self.followup_worker = None

        self.companies_data: list[dict] = []
        self._campaign_profile_id: str | None = None

        self._init_ui()

    # =========================================================================
    # UI BUILD
    # =========================================================================

    def _init_ui(self) -> None:
        layout = QVBoxLayout()
        self.setLayout(layout)
        layout.setSpacing(6)
        layout.setContentsMargins(8, 8, 8, 8)

        # --- HEADER: IMAP check (left)  |  days + load (right) ---
        header_row = QHBoxLayout()
        header_row.setSpacing(8)

        self.check_replies_btn = QPushButton()
        self.check_replies_btn.clicked.connect(self.on_check_replies)
        self.check_replies_btn.setStyleSheet(
            "background-color: #2196F3; color: white; font-size: 13px; padding: 6px 12px;"
        )
        header_row.addWidget(self.check_replies_btn)

        self.imap_progress = QProgressBar()
        self.imap_progress.setValue(0)
        self.imap_progress.setVisible(False)
        self.imap_progress.setFixedWidth(100)
        self.imap_progress.setFixedHeight(18)
        header_row.addWidget(self.imap_progress)

        self.stats_label_imap = QLabel("")
        self.stats_label_imap.setStyleSheet(
            f"color: {ThemeManager.instance().color('accent_blue')}; font-size: 12px;"
        )
        self.stats_label_imap.setVisible(False)
        header_row.addWidget(self.stats_label_imap)

        header_row.addStretch()

        self.days_since_label = QLabel()
        header_row.addWidget(self.days_since_label)

        self.days_spinbox = NoScrollSpinBox()
        self.days_spinbox.setMinimum(1)
        self.days_spinbox.setMaximum(90)
        self.days_spinbox.setValue(self.config.settings.campaign.followup_reminder_days)
        self.days_spinbox.setFixedWidth(55)
        # Auto-save, like the other standalone settings (theme, test mode):
        # this spinbox had no save path at all, so the value silently reset to
        # whatever the setup wizard wrote on every restart.
        self.days_spinbox.valueChanged.connect(self._on_reminder_days_changed)
        header_row.addWidget(self.days_spinbox)

        self.refresh_btn = QPushButton()
        self.refresh_btn.clicked.connect(self.on_refresh_list)
        header_row.addWidget(self.refresh_btn)

        layout.addLayout(header_row)

        self.imap_status = QLabel("")
        self.imap_status.setStyleSheet("font-size: 11px; color: #888;")
        layout.addWidget(self.imap_status)

        # --- TABLE ---
        self.table_group = QGroupBox()
        table_layout = QVBoxLayout()
        self.table_group.setLayout(table_layout)

        # Select-all / deselect-all row
        sel_row = QHBoxLayout()
        self.select_all_btn = QPushButton()
        self.select_all_btn.clicked.connect(self._on_select_all)
        self.deselect_all_btn = QPushButton()
        self.deselect_all_btn.clicked.connect(self._on_deselect_all)
        self.selection_label = QLabel("")
        self.selection_label.setStyleSheet("font-size: 11px; color: #666;")
        sel_row.addWidget(self.select_all_btn)
        sel_row.addWidget(self.deselect_all_btn)
        sel_row.addStretch()
        sel_row.addWidget(self.selection_label)
        table_layout.addLayout(sel_row)

        self.table = QTableWidget()
        self.table.setColumnCount(_NUM_COLS)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setAlternatingRowColors(True)
        self.table.horizontalHeader().setStretchLastSection(True)
        self.table.horizontalHeader().setSectionResizeMode(
            QHeaderView.ResizeMode.ResizeToContents
        )
        self.table.horizontalHeader().setSectionResizeMode(
            _COL_CHECK, QHeaderView.ResizeMode.Fixed
        )
        self.table.setColumnWidth(_COL_CHECK, 36)
        table_layout.addWidget(self.table)

        self.count_label = QLabel()
        self.count_label.setStyleSheet("font-weight: bold; font-size: 12px;")
        table_layout.addWidget(self.count_label)

        layout.addWidget(self.table_group, stretch=1)

        # --- FOOTER: Send Selected Now  |  Schedule Selected  |  progress ---
        footer_row = QHBoxLayout()
        footer_row.setSpacing(8)

        self.send_btn = QPushButton()
        self.send_btn.clicked.connect(self.on_send_selected)
        self.send_btn.setEnabled(False)
        self.send_btn.setStyleSheet(
            "background-color: #4CAF50; color: white; font-size: 13px; padding: 6px 14px;"
        )
        footer_row.addWidget(self.send_btn)

        self.schedule_btn = QPushButton()
        self.schedule_btn.clicked.connect(self.on_schedule_selected)
        self.schedule_btn.setEnabled(False)
        self.schedule_btn.setStyleSheet(
            "background-color: #1A5F6A; color: white; font-size: 13px; padding: 6px 14px;"
        )
        footer_row.addWidget(self.schedule_btn)

        self.send_progress = QProgressBar()
        self.send_progress.setValue(0)
        self.send_progress.setVisible(False)
        self.send_progress.setFixedHeight(18)
        footer_row.addWidget(self.send_progress, stretch=1)

        self.send_status = QLabel("")
        self.send_status.setStyleSheet("font-size: 12px; color: #666;")
        footer_row.addWidget(self.send_status)

        layout.addLayout(footer_row)

        self.retranslate()

    # =========================================================================
    # IMAP CHECK
    # =========================================================================

    def _followup_sending_allowed(self) -> bool:
        """The app-wide brake, asked before the Send button does anything.

        The scheduler is gated at its own source, so this covers the one path
        that does not go through it: a person pressing Send. Checking replies is
        deliberately NOT gated - reading the mailbox sends nothing, and knowing
        who answered is useful precisely while sending is paused.
        """
        if self.config.settings.followup.sending_enabled:
            return True
        logger.info("Send followup refused: follow-up sending is switched off")
        QMessageBox.warning(
            self,
            self.i18n.t(K.followup.sending_off_title),
            self.i18n.t(K.followup.sending_off_text),
        )
        return False

    def _reply_mailbox_ready(self) -> bool:
        """The up-front decision: can this firm's replies be checked at all?

        Asked before anything else happens, by BOTH buttons and through the one
        mailbox ``MainWindow`` resolved. They used to ask separately, from two
        different config shapes, and could disagree about which mailbox holds
        the answers.

        A check that cannot run must stop the send: "nobody answered" and
        "nobody looked" are indistinguishable to everything downstream.
        """
        problem = None if self.mailbox is not None else (
            "reply mailbox not set up: IMAP server, user or password missing"
        )
        if problem is None:
            return True
        logger.warning(f"Followup blocked for profile {self.profile_display_name!r}: {problem}")
        QMessageBox.warning(
            self,
            self.i18n.t(K.followup.reply_mailbox_missing_title),
            self.i18n.t(K.followup.reply_mailbox_missing_text, reason=problem),
        )
        return False

    def on_check_replies(self) -> None:
        if not self._reply_mailbox_ready():
            return
        self.check_replies_btn.setEnabled(False)
        self.imap_progress.setVisible(True)
        self.imap_progress.setValue(0)
        self.stats_label_imap.setVisible(False)
        self.imap_status.setText(self.i18n.t(K.followup.imap_connecting))

        # The whole mailbox, not this profile alone: the watermark is kept per
        # mailbox, so a pass narrowed to one profile that advanced it would hide
        # a co-tenant profile's reply for good. The badge below still reports
        # only this profile's count, so the wider scan is invisible here.
        self._replies_for_this_profile = 0
        worker = ReplyCheckWorker(self.db, self.reply_groups)
        self.imap_worker = worker

        worker.progress.connect(self.on_imap_progress)
        worker.reply_found.connect(self.on_reply_found)
        worker.check_done.connect(self.on_imap_finished)
        worker.error.connect(self.on_imap_error)
        worker.log.connect(self.on_imap_log)
        worker.finished.connect(lambda: self._on_imap_thread_done(worker))

        worker.start()
        logger.info("IMAP check started")

    def on_imap_progress(self, current: int, total: int) -> None:
        self.imap_progress.setMaximum(total)
        self.imap_progress.setValue(current)
        self.imap_status.setText(
            self.i18n.t(K.followup.imap_checking, current=current, total=total)
        )

    def on_reply_found(self, email_sent_id: int, profile_key: str, from_email: str) -> None:
        if profile_key == self.profile_name:
            self._replies_for_this_profile += 1
        logger.info(
            f"Reply found: email_sent_id={email_sent_id}, from={from_email}, "
            f"profile={profile_key or '?'}"
        )

    def on_imap_log(self, message: str) -> None:
        self.imap_status.setText(message)

    def on_imap_finished(self, replies_found: int, accounts: int = 0) -> None:
        self.imap_progress.setVisible(False)
        # The scan covered the whole mailbox; the badge counts THIS firm, which
        # is the number the person clicking the button is asking about.
        replies_found = self._replies_for_this_profile
        badge = self.i18n.t(K.followup.imap_complete, count=replies_found)
        self.stats_label_imap.setText(badge)
        self.stats_label_imap.setVisible(True)
        self.imap_status.setText("")
        logger.info(f"IMAP check complete: {replies_found} replies found")
        # A list loaded before the check still shows the firms that answered —
        # reload it so they cannot be ticked for a followup.
        if replies_found and self.companies_data:
            self.on_refresh_list()

    def on_imap_error(self, error_message: str) -> None:
        self.imap_progress.setVisible(False)
        self.imap_status.setText(f"❌ {error_message}")
        QMessageBox.critical(
            self,
            self.i18n.t(K.followup.imap_error_title),
            self.i18n.t(K.followup.imap_error_text, error=error_message),
        )
        logger.error(f"IMAP check failed: {error_message}")

    def _on_imap_thread_done(self, done_worker) -> None:
        if self.imap_worker is done_worker:
            self.imap_worker = None
        self.check_replies_btn.setEnabled(True)

    # =========================================================================
    # LOAD COMPANIES
    # =========================================================================

    def _on_reminder_days_changed(self, value: int) -> None:
        """Persist the reminder window to config.

        Args:
            value: New number of days shown in the spinbox.
        """
        self.config.settings.campaign.followup_reminder_days = value
        save_settings(self, self.config, quiet=True)

    def on_refresh_list(self) -> None:
        days = self.days_spinbox.value()
        self.refresh_btn.setEnabled(False)
        self.count_label.setText(self.i18n.t(K.followup.loading))

        try:
            self.companies_data = self.campaign_controller.get_companies_for_followup(
                days, profile_name=self.profile_name
            )
            self._populate_table(self.companies_data)
            count = len(self.companies_data)
            self.count_label.setText(self.i18n.t(K.followup.count_label, count=count))
            self._update_footer_buttons()
            self.table.setEnabled(True)
            logger.info(f"Loaded {count} companies for followup (>{days} days)")
        except Exception as e:
            logger.error(f"Failed to load companies: {e}")
            QMessageBox.critical(self, self.i18n.t(K.common.error), str(e))
            self.count_label.setText(self.i18n.t(K.followup.load_error))
        finally:
            self.refresh_btn.setEnabled(True)

    def _populate_table(self, companies: list[dict]) -> None:
        self.table.setSortingEnabled(False)
        self.table.setRowCount(len(companies))

        for row, company in enumerate(companies):
            # Checkbox
            chk = QCheckBox()
            chk.setStyleSheet("margin-left: 8px;")
            chk.stateChanged.connect(self._on_checkbox_changed)
            self.table.setCellWidget(row, _COL_CHECK, chk)

            company_item = QTableWidgetItem(company.get("company_name", "N/A"))
            company_item.setData(_DATA_INDEX_ROLE, row)
            self.table.setItem(row, _COL_COMPANY, company_item)
            self.table.setItem(
                row, _COL_EMAIL, QTableWidgetItem(company.get("email", "N/A"))
            )
            self.table.setItem(
                row, _COL_CEO, QTableWidgetItem(company.get("ceo_name", "N/A"))
            )

            days = int(company.get("days_passed", 0))
            days_item = QTableWidgetItem(str(days))
            days_item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            if days >= 14:
                days_item.setBackground(QColor(255, 200, 200))
            elif days >= 10:
                days_item.setBackground(QColor(255, 235, 150))
            else:
                days_item.setBackground(QColor(200, 255, 200))
            self.table.setItem(row, _COL_DAYS, days_item)

            sent_at = company.get("sent_at")
            if sent_at:
                if hasattr(sent_at, "strftime"):
                    date_str = sent_at.strftime("%d.%m.%Y")
                else:
                    try:
                        from datetime import datetime as _dt

                        date_str = _dt.fromisoformat(str(sent_at)).strftime("%d.%m.%Y")
                    except Exception:
                        date_str = str(sent_at)[:10]
            else:
                date_str = "N/A"
            self.table.setItem(row, _COL_DATE, QTableWidgetItem(date_str))
            self.table.setItem(
                row,
                _COL_STATUS,
                QTableWidgetItem(self.i18n.t(K.status.sent_1)),
            )

        self.table.setSortingEnabled(True)
        self._update_selection_label()

    # =========================================================================
    # SELECTION HELPERS
    # =========================================================================

    def _checked_rows(self) -> list[int]:
        rows = []
        for row in range(self.table.rowCount()):
            widget = self.table.cellWidget(row, _COL_CHECK)
            if isinstance(widget, QCheckBox) and widget.isChecked():
                rows.append(row)
        return rows

    def _data_index(self, row: int) -> int | None:
        """Index into companies_data of the company shown in visual *row*."""
        item = self.table.item(row, _COL_COMPANY)
        if item is None:
            return None
        value = item.data(_DATA_INDEX_ROLE)
        return value if isinstance(value, int) else None

    def _row_for_data_index(self, data_index: int) -> int | None:
        """Visual row currently showing companies_data[*data_index*]."""
        for row in range(self.table.rowCount()):
            if self._data_index(row) == data_index:
                return row
        return None

    def _get_selected_companies(self) -> list[dict]:
        """Companies whose checkbox is ticked, resolved through the stored
        data index — row numbers change when the table is sorted."""
        selected = []
        for row in self._checked_rows():
            idx = self._data_index(row)
            if idx is not None and idx < len(self.companies_data):
                selected.append(self.companies_data[idx])
        return selected

    def _on_select_all(self) -> None:
        for row in range(self.table.rowCount()):
            widget = self.table.cellWidget(row, _COL_CHECK)
            if isinstance(widget, QCheckBox):
                widget.blockSignals(True)
                widget.setChecked(True)
                widget.blockSignals(False)
        self._update_selection_label()
        self._update_footer_buttons()

    def _on_deselect_all(self) -> None:
        for row in range(self.table.rowCount()):
            widget = self.table.cellWidget(row, _COL_CHECK)
            if isinstance(widget, QCheckBox):
                widget.blockSignals(True)
                widget.setChecked(False)
                widget.blockSignals(False)
        self._update_selection_label()
        self._update_footer_buttons()

    def _on_checkbox_changed(self) -> None:
        self._update_selection_label()
        self._update_footer_buttons()

    def _update_selection_label(self) -> None:
        count = len(self._checked_rows())
        self.selection_label.setText(self.i18n.t(K.followup.selected, count=count))

    def _update_footer_buttons(self) -> None:
        has_data = bool(self.companies_data)
        has_selection = bool(self._checked_rows())
        ready = has_data and has_selection and self.followup_worker is None
        self.send_btn.setEnabled(ready)
        self.schedule_btn.setEnabled(ready and self._followup_ctrl is not None)

    # =========================================================================
    # SEND SELECTED NOW
    # =========================================================================

    def on_send_selected(self) -> None:
        if self.followup_worker is not None:
            logger.warning("Followup not started: another manual run is still active")
            return
        if not self._followup_sending_allowed():
            return
        if not self._reply_mailbox_ready():
            return
        selected = self._get_selected_companies()
        if not selected:
            QMessageBox.warning(
                self,
                self.i18n.t(K.followup.no_selection_title),
                self.i18n.t(K.followup.no_selection_text),
            )
            return

        count = len(selected)
        reply = QMessageBox.question(
            self,
            self.i18n.t(K.followup.confirm_title),
            self.i18n.t(K.followup.confirm_text, count=count),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        )
        if reply != QMessageBox.StandardButton.Yes:
            return

        self._start_send_worker(selected)

    def _make_send_worker(self, companies: list[dict]) -> FollowupSendWorker:
        """Create the worker for one send run (raises ProfileUnreadable)."""
        return FollowupSendWorker(
            companies=companies,
            smtp_config=self.smtp_config,
            campaign_settings=self.campaign_settings,
            config=self.config,
            db_manager=self.db,
            pdf_dir=self.pdf_dir,
            profile_name=self.profile_name,
            reply_groups=self.reply_groups,
        )

    def _start_send_worker(self, companies: list[dict]) -> None:
        try:
            worker = self.followup_worker = self._make_send_worker(companies)
        except ProfileUnreadable as exc:
            logger.error(f"Followup not started: {exc}")
            QMessageBox.critical(self, self.i18n.t(K.common.error), str(exc))
            return
        count = len(companies)
        self.send_btn.setEnabled(False)
        self.schedule_btn.setEnabled(False)
        self.refresh_btn.setEnabled(False)
        self.check_replies_btn.setEnabled(False)
        self.table.setEnabled(False)

        self.send_progress.setVisible(True)
        self.send_progress.setValue(0)
        self.send_progress.setMaximum(count)
        self.send_status.setText(self.i18n.t(K.followup.campaign_starting))

        self._campaign_profile_id = self.profile_name
        self._campaign_profile_label = self.profile_display_name or self.profile_name or ""
        self._sending_companies = companies
        # Worker indexes refer to *companies*; remember which companies_data
        # entry each one is, to find its (possibly re-sorted) row later.
        by_identity = {id(c): i for i, c in enumerate(self.companies_data)}
        self._sending_data_indices = [by_identity.get(id(c)) for c in companies]

        worker.company_done.connect(self._on_company_done)
        worker.company_skipped.connect(self._on_company_skipped)
        worker.check_failed.connect(self._on_reply_check_failed)
        worker.progress.connect(self._on_followup_progress)
        worker.status_update.connect(self._on_followup_status)
        worker.finished_stats.connect(
            lambda sent, failed: self._on_followup_finished(worker, sent, failed)
        )
        # Safe disposal: hold the worker alive until its QThread truly stops
        # (built-in finished); _on_followup_finished only clears the references.
        wait_and_release(worker)
        worker.start()

        self.worker_started.emit(worker, count, self._campaign_profile_id)
        logger.info(f"Starting followup campaign: {count} emails")

    def _sending_row(self, index: int) -> int | None:
        """Visual row of the *index*-th company handed to the worker."""
        indices = getattr(self, "_sending_data_indices", [])
        if index >= len(indices) or indices[index] is None:
            return None
        return self._row_for_data_index(indices[index])

    def _paint_row(self, row: int, color: QColor, status_text: str) -> None:
        for col in range(self.table.columnCount()):
            item = self.table.item(row, col)
            if item:
                item.setBackground(color)
        status_item = self.table.item(row, _COL_STATUS)
        if status_item:
            status_item.setText(status_text)

    def _on_company_done(self, index: int, success: bool, name: str) -> None:
        if self.profile_name != self._campaign_profile_id:
            return
        row = self._sending_row(index)
        if row is None:
            return
        self._paint_row(
            row,
            QColor(200, 255, 200) if success else QColor(255, 200, 200),
            self.i18n.t(K.status.sent_2)
            if success
            else self.i18n.t(K.status.failed),
        )

    def _on_company_skipped(self, index: int, name: str) -> None:
        """The firm answered meanwhile — show it instead of a send result."""
        if self.profile_name != self._campaign_profile_id:
            return
        row = self._sending_row(index)
        if row is None:
            return
        self._paint_row(
            row,
            QColor(200, 220, 255),
            self.i18n.t(K.followup.status_replied_skipped),
        )

    def _on_reply_check_failed(self, error: str) -> None:
        """Nothing was sent: the mailbox could not be checked for replies."""
        self._reply_check_failed = True
        QMessageBox.critical(
            self,
            self.i18n.t(K.followup.imap_error_title),
            self.i18n.t(K.followup.reply_check_failed_text, error=error),
        )

    def _on_followup_progress(self, current: int, total: int) -> None:
        if self.profile_name != self._campaign_profile_id:
            return
        self.send_progress.setMaximum(total)
        self.send_progress.setValue(current)

    def _on_followup_status(self, text: str) -> None:
        if self.profile_name == self._campaign_profile_id:
            self.send_status.setText(text)

    def _on_followup_finished(
        self, worker: FollowupSendWorker, sent: int, failed: int
    ) -> None:
        self.worker_stopped.emit(self._campaign_profile_id)
        self.followup_worker = None

        self.send_progress.setVisible(False)
        self.send_status.setText(
            self.i18n.t(K.followup.campaign_complete_status, sent=sent, failed=failed)
        )

        self.refresh_btn.setEnabled(True)
        self.check_replies_btn.setEnabled(True)
        self.table.setEnabled(True)

        if getattr(self, "_reply_check_failed", False):
            # Nothing was sent and the error was already shown — keep the
            # list so the user can retry after fixing the IMAP settings.
            self._reply_check_failed = False
            self.send_status.setText("")
            self._update_footer_buttons()
            return

        if worker.stopped_by_brake or worker.stopped_because:
            self._show_stopped_run(worker, sent, failed)
            return

        total = len(getattr(self, "_sending_companies", []))
        QMessageBox.information(
            self,
            self.i18n.t(K.followup.complete_title),
            self.i18n.t(K.followup.complete_text, sent=sent, failed=failed, total=total),
        )

        self.companies_data = []
        self.table.setRowCount(0)
        self.count_label.setText(self.i18n.t(K.followup.campaign_complete_reload))
        self._update_footer_buttons()

        logger.info(f"Followup campaign finished: {sent} sent, {failed} failed")

    def _show_stopped_run(self, worker: FollowupSendWorker, sent: int, failed: int) -> None:
        """Say why a run ended early, and list the firms that are still to be sent."""
        title, text = (
            (K.followup.sending_off_title, K.followup.stopped_text)
            if worker.stopped_by_brake
            else (K.followup.problem_title, K.followup.problem_text)
        )
        self.send_status.setText(self.i18n.t(title))
        if self.profile_name == self._campaign_profile_id:  # else it is another firm's list
            self.on_refresh_list()
        QMessageBox.warning(
            self,
            self.i18n.t(title),
            self.i18n.t(text, profile=self._campaign_profile_label, sent=sent, failed=failed,
                        reason=worker.stopped_because),
        )

    # =========================================================================
    # SCHEDULE SELECTED
    # =========================================================================

    def on_schedule_selected(self) -> None:
        if self._followup_ctrl is None:
            return

        selected = self._get_selected_companies()
        if not selected:
            QMessageBox.warning(
                self,
                self.i18n.t(K.followup.no_selection_title),
                self.i18n.t(K.followup.no_selection_text),
            )
            return

        from PyQt6.QtCore import QDate, QTime
        from PyQt6.QtWidgets import QSpinBox, QTimeEdit as _QTimeEdit

        default_date = date.today() + timedelta(days=14)
        default_delay = int(
            self.campaign_settings.get("delay_between_emails", 120)
        )

        dlg = QDialog(self)
        dlg.setWindowTitle(self.i18n.t(K.followup.schedule_dialog_title))
        dlg.setMinimumWidth(320)
        dlg_layout = QVBoxLayout(dlg)

        form = QFormLayout()
        form.setLabelAlignment(Qt.AlignmentFlag.AlignRight)

        date_edit = QDateEdit()
        date_edit.setDate(QDate(default_date.year, default_date.month, default_date.day))
        date_edit.setCalendarPopup(True)
        date_edit.setMinimumDate(QDate.currentDate().addDays(1))
        form.addRow(self.i18n.t(K.followup.schedule_dialog_label), date_edit)

        time_edit = _QTimeEdit()
        time_edit.setDisplayFormat("HH:mm")
        time_edit.setTime(QTime(9, 0))
        form.addRow(self.i18n.t(K.followup.schedule_time_label), time_edit)

        delay_spin = QSpinBox()
        delay_spin.setMinimum(0)
        delay_spin.setMaximum(3600)
        delay_spin.setValue(default_delay)
        delay_spin.setSuffix(self.i18n.t(K.followup.schedule_delay_suffix))
        form.addRow(self.i18n.t(K.followup.schedule_delay_label), delay_spin)

        dlg_layout.addLayout(form)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.accepted.connect(dlg.accept)
        buttons.rejected.connect(dlg.reject)
        dlg_layout.addWidget(buttons)

        if dlg.exec() != QDialog.DialogCode.Accepted:
            return

        qdate = date_edit.date()
        chosen_date = date(qdate.year(), qdate.month(), qdate.day())
        date_str = chosen_date.isoformat()

        qtime = time_edit.time()
        time_str = f"{qtime.hour():02d}:{qtime.minute():02d}"

        delay_val = delay_spin.value()
        count = len(selected)

        confirm = QMessageBox.question(
            self,
            self.i18n.t(K.followup.schedule_dialog_title),
            self.i18n.t(
                K.followup.schedule_confirm,
                count=count,
                date=chosen_date.strftime("%d.%m.%Y"),
                time=time_str,
            ),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        )
        if confirm != QMessageBox.StandardButton.Yes:
            return

        email_sent_ids = [c["email_sent_id"] for c in selected]

        try:
            self._followup_ctrl.create_manual(
                profile_id=self.profile_name or "",
                profile_name=self.profile_display_name or self.profile_name or "",
                scheduled_date=date_str,
                email_sent_ids=email_sent_ids,
                time_start=time_str,
                delay_seconds=delay_val,
            )
            QMessageBox.information(
                self,
                self.i18n.t(K.followup.schedule_dialog_title),
                self.i18n.t(
                    K.followup.schedule_success,
                    date=chosen_date.strftime("%d.%m.%Y"),
                    time=time_str,
                ),
            )
            logger.info(
                f"Manual scheduled followup created: {count} emails on {date_str} "
                f"at {time_str}, delay={delay_val}s"
            )
        except Exception as e:
            logger.error(f"Failed to create scheduled followup: {e}")
            QMessageBox.critical(self, self.i18n.t(K.common.error), str(e))

    # =========================================================================
    # PROFILE RESET
    # =========================================================================

    def reset_for_profile(self) -> None:
        self.companies_data = []
        self.table.setRowCount(0)
        self.table.setEnabled(False)
        self.count_label.setText(self.i18n.t(K.followup.count_label, count=0))
        self.stats_label_imap.setText("")
        self.stats_label_imap.setVisible(False)
        self._update_footer_buttons()

    # =========================================================================
    # RETRANSLATE
    # =========================================================================

    def is_busy(self) -> bool:
        """True while a follow-up send or a mailbox read of this tab runs."""
        return any(worker is not None and worker.isRunning()
                   for worker in (self.followup_worker, self.imap_worker))

    def retranslate(self) -> None:
        i18n = self.i18n

        self.table_group.setTitle(i18n.t(K.followup.table_group))
        self.check_replies_btn.setText(i18n.t(K.followup.check_replies_btn))
        self.days_since_label.setText(i18n.t(K.followup.days_since_first))
        self.days_spinbox.setSuffix(i18n.t(K.followup.days_suffix))
        self.refresh_btn.setText(i18n.t(K.followup.refresh_btn))
        self.select_all_btn.setText(i18n.t(K.followup.select_all))
        self.deselect_all_btn.setText(i18n.t(K.followup.deselect_all))
        self.send_btn.setText(i18n.t(K.followup.send_btn))
        self.schedule_btn.setText(i18n.t(K.followup.schedule_btn))

        self.table.setHorizontalHeaderLabels(
            [
                "",
                i18n.t(K.followup.col_company),
                i18n.t(K.followup.col_email),
                i18n.t(K.followup.col_ceo),
                i18n.t(K.followup.col_days_passed),
                i18n.t(K.followup.col_first_email_date),
                i18n.t(K.followup.col_status),
            ]
        )

        if not self.companies_data:
            self.count_label.setText(i18n.t(K.followup.count_label, count=0))
        self._update_selection_label()
