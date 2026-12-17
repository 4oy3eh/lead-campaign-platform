#!/usr/bin/env python3
"""
Stat card widgets for the dashboard: full-size StatCard and compact MiniStatCard.
"""

from PyQt6.QtWidgets import QWidget, QVBoxLayout, QHBoxLayout, QLabel
from PyQt6.QtCore import Qt
from PyQt6.QtGui import QFont, QFontMetrics
from ui.theme import ThemeManager


class StatCard(QWidget):
    """Dashboard stat card displaying an icon, title, large value, and subtitle."""
    
    def __init__(self, icon: str, title: str, value, subtitle: str = "", color: str = "#1976D2"):
        super().__init__()

        # Main layout
        layout = QVBoxLayout()
        self.setLayout(layout)
        layout.setSpacing(10)
        layout.setContentsMargins(20, 16, 20, 16)
        
        # === HEADER: Icon + Title ===
        header = QHBoxLayout()
        header.setSpacing(10)
        
        # Icon
        self.icon_label = QLabel(icon)
        self.icon_label.setStyleSheet("font-size: 24px;")
        header.addWidget(self.icon_label)
        
        # Title
        self.title_label = QLabel(title)
        self.title_label.setStyleSheet("""
            font-size: 11px;
            font-weight: 600;
            letter-spacing: 0.5px;
            text-transform: uppercase;
        """)
        self.title_label.setWordWrap(False)
        header.addWidget(self.title_label)
        header.addStretch()
        
        layout.addLayout(header)
        
        # === VALUE ===
        self.value_label = QLabel(str(value))
        
        value_font = QFont()
        value_font.setPointSize(38)
        value_font.setBold(True)
        self.value_label.setFont(value_font)
        
        self.value_label.setStyleSheet(f"""
            color: {color};
            padding: 8px 0px;
        """)
        
        self.value_label.setWordWrap(True)
        self.value_label.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        
        layout.addWidget(self.value_label)
        
        self._color = color

        # === SUBTITLE ===
        self.subtitle_label = None
        if subtitle:
            self.subtitle_label = QLabel(subtitle)
            self.subtitle_label.setStyleSheet("font-size: 11px; padding-top: 4px;")
            self.subtitle_label.setWordWrap(True)
            layout.addWidget(self.subtitle_label)

        layout.addStretch()
        
        self.setMinimumHeight(150)
        self._apply_card_theme(ThemeManager.instance().current_theme)
        ThemeManager.instance().theme_changed.connect(self._apply_card_theme)
    
    def set_title(self, title: str):
        """Update the card title text."""
        self.title_label.setText(title)
    
    def set_subtitle(self, subtitle: str):
        """Update the card subtitle text, creating the label if it doesn't exist."""
        if self.subtitle_label:
            self.subtitle_label.setText(subtitle)
        elif subtitle:
            self.subtitle_label = QLabel(subtitle)
            self.subtitle_label.setStyleSheet("font-size: 11px; padding-top: 4px;")
            self.subtitle_label.setWordWrap(True)
            self.layout().insertWidget(self.layout().count() - 1, self.subtitle_label)
    
    def update_value(self, value):
        """Set a new value and auto-shrink the font if the text overflows the card width."""
        value_str = str(value)
        self.value_label.setText(value_str)
        
        # Auto-adjust font size if too long
        font = self.value_label.font()
        metrics = QFontMetrics(font)
        text_width = metrics.horizontalAdvance(value_str)
        available_width = self.width() - 40
        
        if text_width > available_width and available_width > 0:
            font_size = 38
            while text_width > available_width and font_size > 20:
                font_size -= 2
                font.setPointSize(font_size)
                metrics = QFontMetrics(font)
                text_width = metrics.horizontalAdvance(value_str)
            
            self.value_label.setFont(font)
    
    def _apply_card_theme(self, _theme_name: str) -> None:
        c = ThemeManager.instance().colors
        self.setStyleSheet(
            f"StatCard {{ border: 1px solid {c['border_card']}; border-radius: 12px; min-width: 180px; }}"
            f"StatCard:hover {{ border: 2px solid {c['border']}; }}"
        )

    def set_color(self, color: str):
        """Change the value label's text color."""
        self._color = color
        current_font = self.value_label.font()
        self.value_label.setStyleSheet(f"color: {color}; padding: 8px 0px;")
        self.value_label.setFont(current_font)


class MiniStatCard(QWidget):
    """Compact stat card with a label and a colored numeric value."""
    
    def __init__(self, label: str, value, color: str = "#1976D2"):
        super().__init__()
        
        layout = QVBoxLayout()
        self.setLayout(layout)
        layout.setSpacing(6)
        layout.setContentsMargins(16, 12, 16, 12)
        
        # Label
        self.label_widget = QLabel(label)
        self.label_widget.setStyleSheet("""
            font-size: 11px;
            font-weight: 600;
        """)
        layout.addWidget(self.label_widget)
        
        # Value
        self.value_label = QLabel(str(value))
        value_font = QFont()
        value_font.setPointSize(22)
        value_font.setBold(True)
        self.value_label.setFont(value_font)
        self.value_label.setStyleSheet(f"color: {color};")
        layout.addWidget(self.value_label)
        
        self.setStyleSheet("""
            MiniStatCard {
                border-radius: 8px;
                min-width: 100px;
            }
        """)
    
    def set_label(self, label: str):
        """Update the mini card's label text."""
        self.label_widget.setText(label)
    
    def update_value(self, value):
        """Set a new value on the mini card."""
        self.value_label.setText(str(value))