#!/usr/bin/env python3
"""
Template Manager Dialog - UI for managing templates
Allows selecting, editing, and creating template sets
"""

from PyQt6.QtWidgets import (
    QDialog, QVBoxLayout, QHBoxLayout, QLabel,
    QComboBox, QPushButton, QTextEdit, QTabWidget,
    QMessageBox, QInputDialog, QWidget, QSplitter
)
from PyQt6.QtCore import Qt, pyqtSignal
from PyQt6.QtGui import QFont
import logging

from shared.i18n import get_i18n, tr
from shared.i18n_keys import K

logger = logging.getLogger(__name__)


class TemplateManagerDialog(QDialog):
    """
    Template Manager Dialog

    Features:
    - Select template set
    - Preview templates
    - Edit templates
    - Create new template sets
    - Validate templates
    """

    # Signal emitted when template set changes
    template_set_changed = pyqtSignal(str)

    def __init__(self, template_loader, parent=None):
        super().__init__(parent)

        self.loader = template_loader
        self.current_template_name = 'letter_1'
        self._i18n = get_i18n()

        self.setGeometry(100, 100, 1000, 700)

        self.init_ui()
        self.retranslate()
        self.load_template_sets()

    def init_ui(self):
        """Initialize UI"""
        layout = QVBoxLayout()
        self.setLayout(layout)

        # Title
        self.title_label = QLabel()
        title_font = QFont()
        title_font.setPointSize(14)
        title_font.setBold(True)
        self.title_label.setFont(title_font)
        layout.addWidget(self.title_label)

        # Template set selector
        selector_layout = QHBoxLayout()

        self.template_set_label = QLabel()
        selector_layout.addWidget(self.template_set_label)

        self.template_set_combo = QComboBox()
        self.template_set_combo.currentTextChanged.connect(self.on_template_set_changed)
        selector_layout.addWidget(self.template_set_combo)

        self.new_set_btn = QPushButton()
        self.new_set_btn.clicked.connect(self.create_new_template_set)
        selector_layout.addWidget(self.new_set_btn)

        self.info_btn = QPushButton()
        self.info_btn.clicked.connect(self.show_template_set_info)
        selector_layout.addWidget(self.info_btn)

        selector_layout.addStretch()
        layout.addLayout(selector_layout)

        # Splitter for tabs and editor
        splitter = QSplitter(Qt.Orientation.Horizontal)

        # Template tabs (left side)
        self.template_tabs = QTabWidget()
        self.template_tabs.currentChanged.connect(self.on_template_tab_changed)

        # Create tabs for each template type
        self.template_editors = {}
        template_types = [
            ('letter_1', 'Letter 1'),
            ('letter_2', 'Letter 2'),
            ('email_1', 'Email 1'),
            ('email_2', 'Email 2'),
            ('address', 'Address'),
            ('contact_max', 'Contact Form'),
        ]

        for template_name, display_name in template_types:
            editor = QTextEdit()
            editor.setPlaceholderText(f"Template content for {display_name}")
            self.template_editors[template_name] = editor
            self.template_tabs.addTab(editor, display_name)

        splitter.addWidget(self.template_tabs)

        # Info panel (right side)
        info_widget = QWidget()
        info_layout = QVBoxLayout()
        info_widget.setLayout(info_layout)

        self.variables_label = QLabel()
        info_layout.addWidget(self.variables_label)

        variables_text = QTextEdit()
        variables_text.setReadOnly(True)
        variables_text.setMaximumHeight(320)
        variables_text.setPlainText("""
{firma}               - Company name → "Müller GmbH"
{anrede}              - Herr/Frau
{nachname}            - Last name → "Müller"
{vorname}             - First name → "Max"
{titel}               - Dr., Prof., etc.
{strasse}             - Street address → "Hauptstraße 123"
{plz}                 - Postal code → "01234"
{ort}                 - City → "Dresden"
{region}              - Region → "Sachsen"
{datum_schreiben_1}   - Letter 1 date (dynamic) → "01.03.2026"
{datum_schreiben_2}   - Letter 2 date (dynamic) → "08.03.2026"
{datum_email_1}       - Email date (dynamic)
{uhrzeit_email_1}     - Email time (dynamic)
{ki_url_text}         - AI industry text (German)
{ki_url_text:english} - AI text in a chosen language (english/russian/italian/…)
{terminlink}          - Calendar link
{anrede_line}         - Full greeting (auto) → "Sehr geehrter Herr Müller,"
{anrede_short}        - Short greeting, name only (auto) → "Herr Müller"
                        (no CEO known → "Damen und Herren")

Example usage:
  {anrede_line}                            → Sehr geehrter Herr Müller,
  Vielen Dank, {anrede_short}.             → Vielen Dank, Herr Müller.

Advanced:
{if variable}...{endif}
{variable|upper}
{variable|default:"N/A"}
        """)
        info_layout.addWidget(variables_text)

        info_layout.addStretch()

        splitter.addWidget(info_widget)
        splitter.setStretchFactor(0, 3)  # Editor gets more space
        splitter.setStretchFactor(1, 1)  # Info panel smaller

        layout.addWidget(splitter)

        # Buttons
        button_layout = QHBoxLayout()

        self.save_btn = QPushButton()
        self.save_btn.clicked.connect(self.save_current_template)
        button_layout.addWidget(self.save_btn)

        self.reload_btn = QPushButton()
        self.reload_btn.clicked.connect(self.reload_templates)
        button_layout.addWidget(self.reload_btn)

        self.validate_btn = QPushButton()
        self.validate_btn.clicked.connect(self.validate_templates)
        button_layout.addWidget(self.validate_btn)

        button_layout.addStretch()

        self.close_btn = QPushButton()
        self.close_btn.clicked.connect(self.accept)
        button_layout.addWidget(self.close_btn)

        layout.addLayout(button_layout)

    def retranslate(self) -> None:
        """Update all UI text to the current language."""
        self.setWindowTitle(tr(K.template_manager.window_title))
        self.title_label.setText(tr(K.template_manager.title))
        self.template_set_label.setText(
            tr(K.template_manager.template_set_label)
        )
        self.new_set_btn.setText(tr(K.template_manager.new_set_btn))
        self.info_btn.setText(tr(K.template_manager.info_btn))
        self.variables_label.setText(
            tr(K.template_manager.variables_label)
        )
        self.save_btn.setText(tr(K.template_manager.save_btn))
        self.reload_btn.setText(tr(K.template_manager.reload_btn))
        self.validate_btn.setText(tr(K.template_manager.validate_btn))
        self.close_btn.setText(tr(K.template_manager.close_btn))

    def load_template_sets(self):
        """Load available template sets into combo"""
        self.template_set_combo.clear()
        sets = self.loader.list_template_sets()
        self.template_set_combo.addItems(sets)

        # Set active set
        if self.loader.active_set:
            index = self.template_set_combo.findText(self.loader.active_set)
            if index >= 0:
                self.template_set_combo.setCurrentIndex(index)

    def on_template_set_changed(self, template_set: str):
        """Handle template set change"""
        if not template_set:
            return

        self.loader.set_active_set(template_set)
        self.load_all_templates()

        # Emit signal
        self.template_set_changed.emit(template_set)

        logger.info(f"✅ Switched to template set: {template_set}")

    def on_template_tab_changed(self, index: int):
        """Handle template tab change"""
        template_names = list(self.template_editors.keys())
        if 0 <= index < len(template_names):
            self.current_template_name = template_names[index]

    def load_all_templates(self):
        """Load all templates into editors"""
        for template_name, editor in self.template_editors.items():
            try:
                content = self.loader.get_template(template_name)
                editor.setPlainText(content)
            except Exception as e:
                editor.setPlainText(f"[Error loading template: {e}]")
                logger.error(f"Failed to load template {template_name}: {e}")

    def save_current_template(self):
        """Save currently visible template"""
        template_name = self.current_template_name
        editor = self.template_editors[template_name]
        content = editor.toPlainText()

        try:
            self.loader.save_template(template_name, content)
            QMessageBox.information(
                self,
                tr(K.template_manager.save_success_title),
                tr(K.template_manager.save_success_text).format(name=template_name),
            )
            logger.info(f"✅ Saved template: {template_name}")
        except Exception as e:
            QMessageBox.critical(
                self,
                tr(K.template_manager.save_error_title),
                tr(K.template_manager.save_error_text).format(error=e),
            )
            logger.error(f"Failed to save template {template_name}: {e}")

    def reload_templates(self):
        """Reload templates from disk"""
        self.loader.reload()
        self.load_all_templates()
        QMessageBox.information(
            self,
            tr(K.template_manager.reload_title),
            tr(K.template_manager.reload_text),
        )
        logger.info("✅ Templates reloaded")

    def validate_templates(self):
        """Validate all templates"""
        validation = self.loader.validate_template_set()

        all_valid = all(validation.values())

        if all_valid:
            QMessageBox.information(
                self,
                tr(K.template_manager.validate_ok_title),
                tr(K.template_manager.validate_ok_text),
            )
        else:
            invalid = [name for name, valid in validation.items() if not valid]
            names_str = "\n".join(f"- {name}" for name in invalid)
            QMessageBox.warning(
                self,
                tr(K.template_manager.validate_fail_title),
                tr(K.template_manager.validate_fail_text).format(names=names_str),
            )

        logger.info(f"Validation result: {validation}")

    def show_template_set_info(self):
        """Show info about current template set"""
        try:
            info = self.loader.get_template_set_info()

            msg = f"""
📋 Template Set Information

Name: {info['display_name']}
Description: {info['description']}
Author: {info['author']}
Version: {info['version']}

Templates: {len(info['templates'])}
{', '.join(info['templates'])}
            """

            QMessageBox.information(
                self,
                tr(K.template_manager.info_title),
                msg,
            )
        except Exception as e:
            QMessageBox.critical(
                self,
                tr(K.template_manager.info_error_title),
                tr(K.template_manager.info_error_text).format(error=e),
            )

    def create_new_template_set(self):
        """Create new template set"""
        # Get name
        name, ok = QInputDialog.getText(
            self,
            tr(K.template_manager.new_set_title),
            tr(K.template_manager.new_set_name_prompt),
        )

        if not ok or not name:
            return

        # Get display name
        display_name, ok = QInputDialog.getText(
            self,
            tr(K.template_manager.new_set_title),
            tr(K.template_manager.new_set_display_prompt),
        )

        if not ok or not display_name:
            return

        # Get description
        description, ok = QInputDialog.getText(
            self,
            tr(K.template_manager.new_set_title),
            tr(K.template_manager.new_set_desc_prompt),
        )

        if not ok:
            return

        # Ask if copy from current
        reply = QMessageBox.question(
            self,
            tr(K.template_manager.copy_title),
            tr(K.template_manager.copy_text),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        )

        copy_from = self.loader.active_set if reply == QMessageBox.StandardButton.Yes else None

        try:
            self.loader.create_template_set(
                name=name,
                display_name=display_name,
                description=description,
                copy_from=copy_from,
            )

            # Reload sets
            self.load_template_sets()

            # Switch to new set
            index = self.template_set_combo.findText(name)
            if index >= 0:
                self.template_set_combo.setCurrentIndex(index)

            QMessageBox.information(
                self,
                tr(K.template_manager.create_success_title),
                tr(K.template_manager.create_success_text).format(name=display_name),
            )

            logger.info(f"✅ Created template set: {name}")

        except Exception as e:
            QMessageBox.critical(
                self,
                tr(K.template_manager.create_error_title),
                tr(K.template_manager.create_error_text).format(error=e),
            )
            logger.error(f"Failed to create template set: {e}")
