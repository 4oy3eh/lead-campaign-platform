#!/usr/bin/env python3
"""
Template Selector Widget
Simple widget for Campaign Tab to select template set
"""

from PyQt6.QtWidgets import (
    QWidget, QHBoxLayout, QLabel, QComboBox, QPushButton, QCheckBox
)
from PyQt6.QtCore import pyqtSignal
import logging

from shared.i18n import tr
from shared.i18n_keys import K

logger = logging.getLogger(__name__)


class TemplateSelectorWidget(QWidget):
    """
    Simple template selector for Campaign Tab

    Features:
    - Enable/disable real-time generation
    - Select template set
    - Open template manager
    """

    # Signals
    generation_mode_changed = pyqtSignal(bool)  # enabled/disabled
    template_set_changed = pyqtSignal(str)      # template set name

    def __init__(self, template_loader, parent=None):
        super().__init__(parent)

        self.loader = template_loader

        self.init_ui()
        self.retranslate()
        self.load_template_sets()

    def init_ui(self):
        """Initialize UI"""
        layout = QHBoxLayout()
        self.setLayout(layout)
        layout.setContentsMargins(0, 0, 0, 0)

        # Enable/disable checkbox
        self.enable_checkbox = QCheckBox()
        self.enable_checkbox.stateChanged.connect(self.on_mode_changed)
        layout.addWidget(self.enable_checkbox)

        # Template set selector
        self.template_label = QLabel()
        layout.addWidget(self.template_label)

        self.template_combo = QComboBox()
        self.template_combo.setMinimumWidth(150)
        self.template_combo.currentTextChanged.connect(self.on_template_changed)
        layout.addWidget(self.template_combo)

        # Manage button
        self.manage_btn = QPushButton()
        self.manage_btn.clicked.connect(self.open_template_manager)
        layout.addWidget(self.manage_btn)

        layout.addStretch()

        # Initially disabled
        self.template_combo.setEnabled(False)
        self.manage_btn.setEnabled(False)

    def retranslate(self) -> None:
        """Update all UI text to the current language."""
        self.enable_checkbox.setText(
            tr(K.template_selector.realtime_label)
        )
        self.enable_checkbox.setToolTip(
            tr(K.template_selector.realtime_tooltip)
        )
        self.template_label.setText(tr(K.template_selector.template_label))
        self.manage_btn.setText(tr(K.template_selector.manage_btn))
        self.manage_btn.setToolTip(
            tr(K.template_selector.manage_tooltip)
        )

    def load_template_sets(self):
        """Load template sets into combo"""
        self.template_combo.clear()
        sets = self.loader.list_template_sets()
        self.template_combo.addItems(sets)

        # Set active
        if self.loader.active_set:
            index = self.template_combo.findText(self.loader.active_set)
            if index >= 0:
                self.template_combo.setCurrentIndex(index)

    def on_mode_changed(self, state):
        """Handle generation mode change"""
        enabled = bool(state)

        # Enable/disable controls
        self.template_combo.setEnabled(enabled)
        self.manage_btn.setEnabled(enabled)

        # Emit signal
        self.generation_mode_changed.emit(enabled)

        logger.info(f"Real-time generation: {'ENABLED' if enabled else 'DISABLED'}")

    def on_template_changed(self, template_set: str):
        """Handle template set change"""
        if not template_set:
            return

        self.loader.set_active_set(template_set)
        self.template_set_changed.emit(template_set)

        logger.info(f"Template set changed: {template_set}")

    def open_template_manager(self):
        """Open template manager dialog"""
        from .template_manager_dialog import TemplateManagerDialog

        dialog = TemplateManagerDialog(self.loader, self)

        # Connect signal to reload sets
        dialog.template_set_changed.connect(lambda: self.load_template_sets())

        dialog.exec()

    def is_enabled(self) -> bool:
        """Check if real-time generation is enabled"""
        return self.enable_checkbox.isChecked()

    def get_template_set(self) -> str:
        """Get selected template set"""
        return self.template_combo.currentText()

    def set_enabled(self, enabled: bool):
        """Set generation mode"""
        self.enable_checkbox.setChecked(enabled)
