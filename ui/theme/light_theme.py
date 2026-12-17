#!/usr/bin/env python3
"""Light theme palette and QSS for the Lead Campaign Platform desktop app."""

from PyQt6.QtGui import QPalette, QColor

COLORS: dict[str, str] = {
    "bg_primary":     "#F5F5F5",
    "bg_secondary":   "#EEEEEE",
    "bg_card":        "#FFFFFF",
    "bg_header":      "#E0E0E0",
    "bg_input":       "#FFFFFF",
    "bg_tooltip":     "#FAFAFA",
    "text_primary":   "#212121",
    "text_secondary": "#616161",
    "text_disabled":  "#9E9E9E",
    "text_placeholder": "#BDBDBD",
    "accent_blue":    "#1976D2",
    "accent_blue_hover": "#1565C0",
    "accent_green":   "#388E3C",
    "accent_red":     "#D32F2F",
    "accent_yellow":  "#F57F17",
    "accent_orange":  "#E64A19",
    "accent_purple":  "#3949AB",
    "accent_teal":    "#455A64",
    "border":         "#BDBDBD",
    "border_card":    "#E0E0E0",
    "warning_bg":     "#FFF3E0",
    "warning_text":   "#E65100",
    "warning_bg2":    "#FFFDE7",
    "warning_text2":  "#F57F17",
    "tab_bg":         "#E0E0E0",
    "tab_selected":   "#FFFFFF",
    "tab_hover":      "#EEEEEE",
    "tab_text":       "#424242",
    "tab_border":     "#1976D2",
    "scrollbar_bg":   "#EEEEEE",
    "scrollbar_handle": "#BDBDBD",
    "scrollbar_hover":  "#9E9E9E",
}

NAME = "light"


def palette() -> QPalette:
    """Return a QPalette that matches the light color scheme."""
    pal = QPalette()
    bg       = QColor(COLORS["bg_primary"])
    bg2      = QColor(COLORS["bg_secondary"])
    bg_card  = QColor(COLORS["bg_card"])
    text     = QColor(COLORS["text_primary"])
    text_dis = QColor(COLORS["text_disabled"])
    accent   = QColor(COLORS["accent_blue"])

    pal.setColor(QPalette.ColorRole.Window,          bg)
    pal.setColor(QPalette.ColorRole.WindowText,      text)
    pal.setColor(QPalette.ColorRole.Base,            bg_card)
    pal.setColor(QPalette.ColorRole.AlternateBase,   bg2)
    pal.setColor(QPalette.ColorRole.Text,            text)
    pal.setColor(QPalette.ColorRole.BrightText,      QColor("#000000"))
    pal.setColor(QPalette.ColorRole.Button,          bg2)
    pal.setColor(QPalette.ColorRole.ButtonText,      text)
    pal.setColor(QPalette.ColorRole.Highlight,       accent)
    pal.setColor(QPalette.ColorRole.HighlightedText, QColor("#FFFFFF"))
    pal.setColor(QPalette.ColorRole.Link,            accent)
    pal.setColor(QPalette.ColorRole.LinkVisited,     QColor("#512DA8"))
    pal.setColor(QPalette.ColorRole.ToolTipBase,     QColor(COLORS["bg_tooltip"]))
    pal.setColor(QPalette.ColorRole.ToolTipText,     text)
    pal.setColor(QPalette.ColorRole.PlaceholderText, QColor(COLORS["text_placeholder"]))
    # Disabled group
    pal.setColor(QPalette.ColorGroup.Disabled, QPalette.ColorRole.WindowText, text_dis)
    pal.setColor(QPalette.ColorGroup.Disabled, QPalette.ColorRole.Text,       text_dis)
    pal.setColor(QPalette.ColorGroup.Disabled, QPalette.ColorRole.ButtonText, text_dis)
    return pal


def global_qss() -> str:
    """Return the global QSS stylesheet for the light theme."""
    c = COLORS
    return f"""
QWidget {{
    background-color: {c["bg_primary"]};
    color: {c["text_primary"]};
    font-size: 13px;
}}
QMainWindow, QDialog {{
    background-color: {c["bg_primary"]};
}}
QTabWidget::pane {{
    border: 1px solid {c["border"]};
    border-top: 2px solid {c["accent_blue"]};
    background: {c["bg_primary"]};
}}
QTabBar {{
    qproperty-expanding: true;
    background: transparent;
}}
QTabBar::tab {{
    background: {c["tab_bg"]};
    color: {c["tab_text"]};
    border: 1px solid {c["border"]};
    border-bottom: none;
    padding: 10px 16px;
    margin-right: 1px;
    font-size: 13px;
    min-width: 60px;
}}
QTabBar::tab:selected {{
    background: {c["tab_selected"]};
    color: #000000;
    border-top: 2px solid {c["tab_border"]};
    font-weight: 600;
}}
QTabBar::tab:hover:!selected {{
    background: {c["tab_hover"]};
    color: #000000;
}}
QGroupBox {{
    border: 1px solid {c["border"]};
    border-radius: 4px;
    margin-top: 8px;
    padding-top: 8px;
    color: {c["text_primary"]};
}}
QGroupBox::title {{
    subcontrol-origin: margin;
    left: 8px;
    padding: 0 4px;
    color: {c["text_secondary"]};
}}
QLineEdit, QTextEdit, QPlainTextEdit, QSpinBox, QDoubleSpinBox, QComboBox {{
    background-color: {c["bg_input"]};
    color: {c["text_primary"]};
    border: 1px solid {c["border"]};
    border-radius: 4px;
    padding: 4px 6px;
    selection-background-color: {c["accent_blue"]};
    selection-color: #FFFFFF;
}}
QLineEdit:focus, QTextEdit:focus, QPlainTextEdit:focus,
QSpinBox:focus, QDoubleSpinBox:focus, QComboBox:focus {{
    border: 1px solid {c["accent_blue"]};
}}
QLineEdit:disabled, QTextEdit:disabled, QPlainTextEdit:disabled,
QSpinBox:disabled, QDoubleSpinBox:disabled, QComboBox:disabled {{
    color: {c["text_disabled"]};
    background-color: {c["bg_secondary"]};
}}
QComboBox::drop-down {{
    border: none;
    width: 20px;
}}
QComboBox QAbstractItemView {{
    background-color: {c["bg_card"]};
    color: {c["text_primary"]};
    border: 1px solid {c["border"]};
    selection-background-color: {c["accent_blue"]};
    selection-color: #FFFFFF;
}}
QPushButton {{
    background-color: {c["bg_secondary"]};
    color: {c["text_primary"]};
    border: 1px solid {c["border"]};
    border-radius: 4px;
    padding: 6px 12px;
}}
QPushButton:hover {{
    background-color: {c["tab_hover"]};
    border-color: {c["accent_blue"]};
}}
QPushButton:pressed {{
    background-color: {c["bg_header"]};
}}
QPushButton:disabled {{
    color: {c["text_disabled"]};
    background-color: {c["bg_secondary"]};
    border-color: {c["bg_secondary"]};
}}
QCheckBox, QRadioButton {{
    color: {c["text_primary"]};
    spacing: 6px;
}}
QCheckBox::indicator, QRadioButton::indicator {{
    width: 14px;
    height: 14px;
    border: 1px solid {c["border"]};
    background: {c["bg_input"]};
    border-radius: 2px;
}}
QCheckBox::indicator:checked {{
    background: {c["accent_blue"]};
    border-color: {c["accent_blue"]};
}}
QRadioButton::indicator {{
    border-radius: 7px;
}}
QRadioButton::indicator:checked {{
    background: {c["accent_blue"]};
    border-color: {c["accent_blue"]};
}}
QLabel {{
    color: {c["text_primary"]};
    background: transparent;
}}
QScrollBar:vertical {{
    background: {c["scrollbar_bg"]};
    width: 10px;
    border-radius: 5px;
}}
QScrollBar::handle:vertical {{
    background: {c["scrollbar_handle"]};
    min-height: 20px;
    border-radius: 5px;
}}
QScrollBar::handle:vertical:hover {{
    background: {c["scrollbar_hover"]};
}}
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{
    height: 0px;
}}
QScrollBar:horizontal {{
    background: {c["scrollbar_bg"]};
    height: 10px;
    border-radius: 5px;
}}
QScrollBar::handle:horizontal {{
    background: {c["scrollbar_handle"]};
    min-width: 20px;
    border-radius: 5px;
}}
QScrollBar::handle:horizontal:hover {{
    background: {c["scrollbar_hover"]};
}}
QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal {{
    width: 0px;
}}
QTableWidget, QTableView, QListView, QTreeView {{
    background-color: {c["bg_card"]};
    alternate-background-color: {c["bg_secondary"]};
    color: {c["text_primary"]};
    border: 1px solid {c["border"]};
    gridline-color: {c["border"]};
    selection-background-color: {c["accent_blue"]};
    selection-color: #FFFFFF;
}}
QHeaderView::section {{
    background-color: {c["bg_header"]};
    color: {c["text_secondary"]};
    border: 1px solid {c["border"]};
    padding: 4px 6px;
    font-weight: 600;
}}
QProgressBar {{
    background-color: {c["bg_secondary"]};
    border: 1px solid {c["border"]};
    border-radius: 4px;
    text-align: center;
    color: {c["text_primary"]};
}}
QProgressBar::chunk {{
    background-color: {c["accent_blue"]};
    border-radius: 3px;
}}
QToolTip {{
    background-color: {c["bg_tooltip"]};
    color: {c["text_primary"]};
    border: 1px solid {c["border"]};
    padding: 4px;
}}
QStatusBar {{
    background-color: {c["bg_secondary"]};
    color: {c["text_secondary"]};
}}
QSplitter::handle {{
    background: {c["border"]};
}}
QMenuBar {{
    background-color: {c["bg_secondary"]};
    color: {c["text_primary"]};
}}
QMenuBar::item:selected {{
    background-color: {c["bg_header"]};
}}
QMenu {{
    background-color: {c["bg_card"]};
    color: {c["text_primary"]};
    border: 1px solid {c["border"]};
}}
QMenu::item:selected {{
    background-color: {c["accent_blue"]};
    color: #FFFFFF;
}}
QScrollArea {{
    border: none;
    background: transparent;
}}
"""
