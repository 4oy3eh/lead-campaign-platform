#!/usr/bin/env python3
"""
Dashboard tab with stat cards, failed-items tables, and CSV export.
All text uses i18n translation keys.
"""

from PyQt6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QLabel, QPushButton,
    QTableWidget, QTableWidgetItem, QHeaderView, QGroupBox,
)
from PyQt6.QtCore import QTimer, Qt, pyqtSignal
from PyQt6.QtGui import QFont, QColor
from datetime import datetime
import logging

from ui.widgets.stat_card import StatCard
from controllers.stats_controller import StatsController
from shared.i18n import get_i18n
from shared.i18n_keys import K

logger = logging.getLogger(__name__)


class DashboardTab(QWidget):
    """Dashboard showing today's stats, 7-day trend, and failed items. Auto-refreshes every 30s."""
    
    refresh_requested = pyqtSignal()
    
    def __init__(self, db_manager, config, profile_name: str = 'default'):
        super().__init__()

        self.db = db_manager
        self.config = config
        self.stats_controller = StatsController(db_manager, config, profile_name=profile_name)
        self.current_stats = {}
        self.i18n = get_i18n()
        
        self.init_ui()
        
        # Auto-refresh every 30 seconds
        self.refresh_timer = QTimer()
        self.refresh_timer.timeout.connect(self.refresh_stats)
        self.refresh_timer.start(30000)

        # Defer initial load so the window can render first (avoids startup freeze).
        QTimer.singleShot(0, self.refresh_stats)
        
        logger.info("📊 Dashboard tab initialized")
    
    def init_ui(self):
        """Build layout: header, 5 stat cards (all profiles), failed-emails table, footer."""
        layout = QVBoxLayout()
        self.setLayout(layout)
        layout.setSpacing(16)
        layout.setContentsMargins(16, 16, 16, 16)

        # === HEADER ===
        header_layout = QHBoxLayout()

        self.title_label = QLabel()
        title_font = QFont()
        title_font.setPointSize(18)
        title_font.setBold(True)
        self.title_label.setFont(title_font)
        header_layout.addWidget(self.title_label)

        header_layout.addStretch()

        self.refresh_btn = QPushButton()
        self.refresh_btn.clicked.connect(self.refresh_stats)
        self.refresh_btn.setFixedHeight(36)
        self.refresh_btn.setStyleSheet("""
            QPushButton {
                background-color: #2196F3; color: white; border: none;
                border-radius: 6px; padding: 8px 20px; font-weight: 500; font-size: 13px;
            }
            QPushButton:hover { background-color: #1976D2; }
        """)
        header_layout.addWidget(self.refresh_btn)

        layout.addLayout(header_layout)

        # === 5 STAT CARDS (single row, all profiles) ===
        cards_row = QHBoxLayout()
        cards_row.setSpacing(12)

        self.sent_card = StatCard("📧", "", 0, "", "#2196F3")
        self.total_sent_card = StatCard("📨", "", 0, "", "#1976D2")
        self.forms_card = StatCard("📝", "", 0, "", "#9C27B0")
        self.success_card = StatCard("✅", "", "0%", "", "#4CAF50")
        self.waited_card = StatCard("⏳", "", "0 min", "", "#FF9800")

        for card in (self.sent_card, self.total_sent_card, self.forms_card,
                     self.success_card, self.waited_card):
            cards_row.addWidget(card)

        layout.addLayout(cards_row)

        # === FAILED EMAILS TABLE ===
        self.failed_group = QGroupBox()
        failed_layout = QVBoxLayout()
        self.failed_group.setLayout(failed_layout)

        self.failed_emails_table = QTableWidget()
        self.failed_emails_table.setColumnCount(5)
        self._setup_table_style(self.failed_emails_table)
        failed_layout.addWidget(self.failed_emails_table)

        layout.addWidget(self.failed_group, stretch=1)

        # === FOOTER ===
        footer_layout = QHBoxLayout()

        self.last_updated_label = QLabel()
        self.last_updated_label.setStyleSheet("font-size: 11px; color: #999;")
        footer_layout.addWidget(self.last_updated_label)

        footer_layout.addStretch()

        self.stats_label = QLabel("")
        self.stats_label.setStyleSheet("font-size: 11px; color: #999;")
        footer_layout.addWidget(self.stats_label)

        layout.addLayout(footer_layout)

        # Apply translations
        self.retranslate()
    
    def retranslate(self):
        """Update all labels, card titles, and table headers to the current language."""
        i18n = self.i18n

        # Header
        self.title_label.setText(f"📊 {i18n.t(K.dashboard.title)}")
        self.refresh_btn.setText(f"🔄 {i18n.t(K.common.refresh)}")

        # Stat cards
        self.sent_card.set_title(i18n.t(K.dashboard.sent_today))
        self.sent_card.set_subtitle(i18n.t(K.dashboard.all_profiles))

        self.total_sent_card.set_title(i18n.t(K.dashboard.total_sent))
        self.total_sent_card.set_subtitle(i18n.t(K.dashboard.all_profiles))

        self.forms_card.set_title(i18n.t(K.dashboard.forms_sent))
        self.forms_card.set_subtitle(i18n.t(K.dashboard.all_profiles))

        self.success_card.set_title(i18n.t(K.dashboard.success_rate))
        self.success_card.set_subtitle(i18n.t(K.dashboard.today))

        self.waited_card.set_title(i18n.t(K.dashboard.waited_today))
        self.waited_card.set_subtitle(i18n.t(K.dashboard.gemini_idle))

        # Failed section
        self.failed_group.setTitle(f"❌ {i18n.t(K.dashboard.todays_failed)}")

        # Table headers
        headers = [
            i18n.t(K.tracking.time),
            i18n.t(K.tracking.company),
            i18n.t(K.tracking.city),
            i18n.t(K.tracking.email),
            i18n.t(K.tracking.error),
        ]
        self.failed_emails_table.setHorizontalHeaderLabels(headers)
    
    def _setup_table_style(self, table: QTableWidget):
        """Apply consistent styling to a failed-items table."""
        table.setAlternatingRowColors(True)
        table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        table.verticalHeader().setVisible(False)
        table.setMinimumHeight(200)
        
        header = table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(3, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(4, QHeaderView.ResizeMode.Stretch)
        
        table.setStyleSheet("""
            QTableWidget {
                border: 1px solid #E0E0E0; border-radius: 4px;
            }
            QTableWidget::item { padding: 8px; }
            QTableWidget::item:selected { background-color: #FFEBEE; }
        """)
    
    def update_profile(self, profile_name: str) -> None:
        """Switch to a different profile — refresh is triggered via MainWindow async path."""
        self.stats_controller.profile_name = profile_name

    def refresh_stats(self):
        """Fetch stats synchronously and apply — kept for button-click / backward compat."""
        try:
            cross = self.stats_controller.get_dashboard_stats_all_profiles()
            single = self.stats_controller.get_dashboard_stats()
            self.apply_stats(cross, single)
        except Exception as e:
            logger.error(f"Failed to refresh dashboard: {e}", exc_info=True)

    def apply_stats(self, cross: dict, single: dict) -> None:
        """Apply pre-fetched stats dicts to the UI (call on main thread)."""
        try:
            self.current_stats = single

            self.sent_card.update_value(self._format_number(cross["sent_today"]))
            self.total_sent_card.update_value(self._format_number(cross["total_sent"]))
            self.forms_card.update_value(self._format_number(cross["forms_sent"]))
            self.success_card.update_value(f"{int(round(cross['success_rate']))}%")
            waited_min = cross["waited_today_sec"] // 60
            self.waited_card.update_value(
                f"{waited_min} min" if waited_min else f"{cross['waited_today_sec']} s"
            )

            self._update_failed_table(self.failed_emails_table, single['failed_emails_today'], 5)
            self._update_footer_stats(single)

            now = datetime.now().strftime("%H:%M:%S")
            self.last_updated_label.setText(self.i18n.t(K.dashboard.last_updated, time=now))
            logger.debug("✅ Dashboard stats applied")
        except Exception as e:
            logger.error(f"Failed to apply dashboard stats: {e}", exc_info=True)
    
    def _format_number(self, num: int) -> str:
        """Format numbers >= 1000 with space separators (e.g. 1 234)."""
        if num >= 1000:
            return f"{num:,}".replace(",", " ")
        return str(num)
    
    def _update_failed_table(self, table: QTableWidget, failed: list, total_cols: int):
        """Populate a failed-items table or show a 'no failures' placeholder."""
        table.setRowCount(0)
        
        if not failed:
            table.insertRow(0)
            no_data = QTableWidgetItem(f"✅ {self.i18n.t(K.dashboard.no_failures)}")
            no_data.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            no_data.setForeground(QColor(76, 175, 80))
            table.setItem(0, 0, no_data)
            table.setSpan(0, 0, 1, total_cols)
            return
        
        table.clearSpans()
        
        for item in failed:
            row = table.rowCount()
            table.insertRow(row)
            
            table.setItem(row, 0, QTableWidgetItem(item['time']))
            table.setItem(row, 1, QTableWidgetItem(item['company']))
            table.setItem(row, 2, QTableWidgetItem(item['city']))
            
            col3_value = item.get('email') or item.get('website', '')
            table.setItem(row, 3, QTableWidgetItem(col3_value))
            
            error_item = QTableWidgetItem(item['error'])
            error_item.setForeground(QColor(244, 67, 54))
            table.setItem(row, 4, error_item)
    
    def _update_footer_stats(self, stats: dict):
        """Update footer with last-7-days email total."""
        last_7 = stats.get('last_7_days', [])
        
        if not last_7:
            self.stats_label.setText("")
            return
        
        total_7days = sum(item['count'] for item in last_7)
        self.stats_label.setText(f"{self.i18n.t(K.dashboard.last_7_days)}: {total_7days} {self.i18n.t(K.dashboard.emails)}")
    

    def get_current_stats(self) -> dict:
        """Return the most recently fetched dashboard statistics dict."""
        return self.current_stats