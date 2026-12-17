#!/usr/bin/env python3
"""
Logs tab with level filtering, search, auto-scroll, and export.
"""

from PyQt6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QTextEdit, QPushButton,
    QLineEdit, QLabel, QButtonGroup, QRadioButton, QCheckBox,
    QFileDialog, QMessageBox
)
from PyQt6.QtCore import Qt, pyqtSlot
from PyQt6.QtGui import QTextCursor, QFont
from datetime import datetime
import logging

from shared.i18n import get_i18n
from shared.i18n_keys import K

logger = logging.getLogger(__name__)


class LogsTab(QWidget):
    """Live log viewer with level filtering, text search, auto-scroll, and file export."""
    
    def __init__(self):
        super().__init__()
        
        self.all_logs = []
        self.max_logs = 1000
        self.current_filter = 'ALL'
        self.auto_scroll = True
        self.i18n = get_i18n()
        
        self.init_ui()
        
        logger.info("📝 Logs tab initialized")
    
    def init_ui(self):
        """Build layout: header with search/buttons, filter radios, log display, footer."""
        layout = QVBoxLayout()
        self.setLayout(layout)
        layout.setSpacing(12)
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
        
        # Search
        search_label = QLabel("🔍")
        search_label.setStyleSheet("font-size: 16px;")
        header_layout.addWidget(search_label)
        
        self.search_input = QLineEdit()
        self.search_input.setFixedWidth(200)
        self.search_input.textChanged.connect(self.filter_logs)
        header_layout.addWidget(self.search_input)
        
        # Clear button
        self.clear_btn = QPushButton()
        self.clear_btn.clicked.connect(self.clear_logs)
        self.clear_btn.setFixedHeight(32)
        self.clear_btn.setStyleSheet("""
            QPushButton {
                background-color: #F44336; color: white; border: none;
                border-radius: 4px; padding: 6px 16px; font-size: 12px;
            }
            QPushButton:hover { background-color: #D32F2F; }
        """)
        header_layout.addWidget(self.clear_btn)
        
        # Export button
        self.export_btn = QPushButton()
        self.export_btn.clicked.connect(self.export_logs)
        self.export_btn.setFixedHeight(32)
        self.export_btn.setStyleSheet("""
            QPushButton {
                background-color: #4CAF50; color: white; border: none;
                border-radius: 4px; padding: 6px 16px; font-size: 12px;
            }
            QPushButton:hover { background-color: #388E3C; }
        """)
        header_layout.addWidget(self.export_btn)
        
        layout.addLayout(header_layout)
        
        # === FILTERS ===
        filter_layout = QHBoxLayout()
        filter_layout.setSpacing(8)
        
        self.filter_group = QButtonGroup()
        
        self.all_btn = QRadioButton()
        self.all_btn.setChecked(True)
        self.all_btn.toggled.connect(lambda: self.set_filter('ALL'))
        self.filter_group.addButton(self.all_btn)
        filter_layout.addWidget(self.all_btn)
        
        self.debug_btn = QRadioButton()
        self.debug_btn.toggled.connect(lambda: self.set_filter('DEBUG'))
        self.filter_group.addButton(self.debug_btn)
        filter_layout.addWidget(self.debug_btn)
        
        self.info_btn = QRadioButton()
        self.info_btn.toggled.connect(lambda: self.set_filter('INFO'))
        self.filter_group.addButton(self.info_btn)
        filter_layout.addWidget(self.info_btn)
        
        self.warn_btn = QRadioButton()
        self.warn_btn.toggled.connect(lambda: self.set_filter('WARNING'))
        self.filter_group.addButton(self.warn_btn)
        filter_layout.addWidget(self.warn_btn)
        
        self.error_btn = QRadioButton()
        self.error_btn.toggled.connect(lambda: self.set_filter('ERROR'))
        self.filter_group.addButton(self.error_btn)
        filter_layout.addWidget(self.error_btn)
        
        filter_layout.addStretch()
        
        layout.addLayout(filter_layout)
        
        # === LOG DISPLAY ===
        self.log_display = QTextEdit()
        self.log_display.setReadOnly(True)
        self.log_display.setFont(QFont("Courier", 10))
        self.log_display.setStyleSheet("""
            QTextEdit {
                background-color: #1E1E1E;
                color: #D4D4D4;
                border: 1px solid #3C3C3C;
                border-radius: 4px;
                padding: 8px;
            }
        """)
        layout.addWidget(self.log_display)
        
        # === FOOTER ===
        footer_layout = QHBoxLayout()
        
        self.auto_scroll_cb = QCheckBox()
        self.auto_scroll_cb.setChecked(True)
        self.auto_scroll_cb.stateChanged.connect(self.toggle_auto_scroll)
        footer_layout.addWidget(self.auto_scroll_cb)
        
        footer_layout.addStretch()
        
        self.count_label = QLabel()
        self.count_label.setStyleSheet("font-size: 11px; color: #999;")
        footer_layout.addWidget(self.count_label)
        
        layout.addLayout(footer_layout)
        
        # Apply translations
        self.retranslate()
    
    def retranslate(self):
        """Update all labels, buttons, and filter text to the current language."""
        i18n = self.i18n
        
        self.title_label.setText(f"📝 {i18n.t(K.logs.title)}")
        self.search_input.setPlaceholderText(i18n.t(K.logs.search_placeholder))
        self.clear_btn.setText(f"🗑️ {i18n.t(K.common.clear)}")
        self.export_btn.setText(f"📥 {i18n.t(K.common.export)}")
        
        self.all_btn.setText(f"✅ {i18n.t(K.logs.all)}")
        self.debug_btn.setText(f"🐛 {i18n.t(K.logs.debug)}")
        self.info_btn.setText(f"ℹ️ {i18n.t(K.logs.info)}")
        self.warn_btn.setText(f"⚠️ {i18n.t(K.logs.warning)}")
        self.error_btn.setText(f"❌ {i18n.t(K.logs.error)}")
        
        self.auto_scroll_cb.setText(i18n.t(K.logs.auto_scroll))
        self.count_label.setText(i18n.t(K.logs.lines, current=len(self.all_logs), max=self.max_logs))
    
    @pyqtSlot(str, str, str)
    def append_log(self, timestamp: str, level: str, message: str):
        """Append a log entry to the buffer and display it if it matches the current filter."""
        self.all_logs.append((timestamp, level, message))
        
        if len(self.all_logs) > self.max_logs:
            self.all_logs.pop(0)
        
        if self._matches_filter(level):
            self._append_to_display(timestamp, level, message)
        
        self.count_label.setText(self.i18n.t(K.logs.lines, current=len(self.all_logs), max=self.max_logs))
    
    def _append_to_display(self, timestamp: str, level: str, message: str):
        """Render one log line as color-coded HTML and auto-scroll if enabled."""
        color = self._get_level_color(level)
        
        html = f'<span style="color: #888;">{timestamp}</span> '
        html += f'<span style="color: {color}; font-weight: bold;">{level:8s}</span> '
        html += f'<span style="color: #D4D4D4;">{message}</span>'
        
        self.log_display.append(html)
        
        if self.auto_scroll:
            cursor = self.log_display.textCursor()
            cursor.movePosition(QTextCursor.MoveOperation.End)
            self.log_display.setTextCursor(cursor)
    
    def _matches_filter(self, level: str) -> bool:
        """Return True if the log level passes the current filter."""
        if self.current_filter == 'ALL':
            return True
        return level == self.current_filter
    
    def _get_level_color(self, level: str) -> str:
        """Map a log level name to its display color hex code."""
        colors = {
            'DEBUG': '#9E9E9E',
            'INFO': '#2196F3',
            'WARNING': '#FF9800',
            'ERROR': '#F44336',
            'CRITICAL': '#B71C1C'
        }
        return colors.get(level, '#D4D4D4')
    
    def set_filter(self, filter_level: str):
        """[Filter Radio Buttons] Set the active log level filter and refresh the display."""
        self.current_filter = filter_level
        self.filter_logs()
    
    def filter_logs(self):
        """Rebuild the display from the log buffer applying level filter and search text."""
        search_text = self.search_input.text().lower()
        
        self.log_display.clear()
        
        for timestamp, level, message in self.all_logs:
            if not self._matches_filter(level):
                continue
            
            if search_text and search_text not in message.lower():
                continue
            
            self._append_to_display(timestamp, level, message)
    
    def toggle_auto_scroll(self, state):
        """[Checkbox: Auto-scroll] Enable or disable automatic scrolling to the latest log entry."""
        self.auto_scroll = (state == Qt.CheckState.Checked.value)
    
    def clear_logs(self):
        """[Button: Clear] Confirm and discard all log entries from the buffer and display."""
        reply = QMessageBox.question(
            self,
            self.i18n.t(K.common.clear),
            self.i18n.t(K.logs.clear_confirm),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No
        )
        
        if reply == QMessageBox.StandardButton.Yes:
            self.all_logs.clear()
            self.log_display.clear()
            self.count_label.setText(self.i18n.t(K.logs.lines, current=0, max=self.max_logs))
            logger.info("Logs cleared")
    
    def export_logs(self):
        """[Button: Export] Save all buffered log entries to a text file via file dialog."""
        try:
            default_name = f"lcp_logs_{datetime.now().strftime('%Y%m%d_%H%M%S')}.txt"
            
            filepath, _ = QFileDialog.getSaveFileName(
                self,
                self.i18n.t(K.common.export),
                default_name,
                "Text Files (*.txt);;All Files (*)"
            )
            
            if not filepath:
                return
            
            with open(filepath, 'w', encoding='utf-8') as f:
                for timestamp, level, message in self.all_logs:
                    f.write(f"{timestamp} {level:8s} {message}\n")
            
            QMessageBox.information(
                self,
                self.i18n.t(K.common.success),
                self.i18n.t(K.logs.export_success, filepath=filepath, count=len(self.all_logs))
            )
            
            logger.info(f"✅ Logs exported to {filepath}")
        
        except Exception as e:
            logger.error(f"Failed to export logs: {e}")
            QMessageBox.critical(
                self,
                self.i18n.t(K.common.error),
                self.i18n.t(K.logs.export_failed, error=str(e))
            )