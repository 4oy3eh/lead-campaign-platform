#!/usr/bin/env python3
"""
Language selector toggle button (EN / DE).
"""

from PyQt6.QtWidgets import QPushButton
from PyQt6.QtCore import pyqtSignal, Qt
from shared.i18n import get_i18n
from shared.i18n_keys import K
from ui.theme import ThemeManager


class LanguageSelector(QPushButton):
    """Toggle button that switches between EN and DE, emitting language_changed(str)."""
    
    language_changed = pyqtSignal(str)
    
    def __init__(self, current_lang: str = 'en'):
        super().__init__()
        
        self.current_lang = current_lang
        
        # Setup button
        self.setFixedSize(60, 32)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        
        # Connect click
        self.clicked.connect(self.toggle_language)
        self._apply_theme(ThemeManager.instance().current_theme)
        ThemeManager.instance().theme_changed.connect(self._apply_theme)
        
        # Update display
        self.update_display()
    
    def toggle_language(self):
        """Switch language and emit language_changed signal."""
        if self.current_lang == 'en':
            self.current_lang = 'de'
        else:
            self.current_lang = 'en'
        
        self.update_display()
        self.language_changed.emit(self.current_lang)
    
    def set_language(self, lang: str):
        """Set the active language without emitting a signal."""
        if lang in ['en', 'de']:
            self.current_lang = lang
            self.update_display()
    
    def _apply_theme(self, _theme_name: str) -> None:
        c = ThemeManager.instance().colors
        self.setStyleSheet(
            f"QPushButton {{ background-color: {c['accent_blue']}; color: white; border: none;"
            f" border-radius: 6px; font-weight: 600; font-size: 11px; }}"
            f"QPushButton:hover {{ background-color: {c['accent_blue_hover']}; }}"
            f"QPushButton:pressed {{ background-color: {c['accent_blue_hover']}; }}"
        )

    def update_display(self):
        """Refresh the button label and tooltip based on the current language."""
        i18n = get_i18n()
        if self.current_lang == 'en':
            self.setText("🇬🇧 EN")
            self.setToolTip(i18n.t(K.common.switch_to_de))
        else:
            self.setText("🇩🇪 DE")
            self.setToolTip(i18n.t(K.common.switch_to_en))