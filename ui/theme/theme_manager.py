#!/usr/bin/env python3
"""Central theme manager — single source of truth for colors and live theme switching."""

import logging
from typing import TYPE_CHECKING

from PyQt6.QtWidgets import QApplication
from PyQt6.QtCore import QObject, pyqtSignal

from ui.theme import dark_theme, light_theme

if TYPE_CHECKING:
    pass

logger = logging.getLogger(__name__)

_THEMES = {
    "dark":  dark_theme,
    "light": light_theme,
}

_DEFAULT_THEME = "dark"


class ThemeManager(QObject):
    """Singleton that owns QPalette + global QSS and emits theme_changed on switch."""

    theme_changed = pyqtSignal(str)  # emits theme name: "dark" | "light"

    _instance: "ThemeManager | None" = None

    def __init__(self) -> None:
        super().__init__()
        self._current: str = _DEFAULT_THEME

    @classmethod
    def instance(cls) -> "ThemeManager":
        if cls._instance is None:
            cls._instance = ThemeManager()
        return cls._instance

    @property
    def current_theme(self) -> str:
        return self._current

    @property
    def colors(self) -> dict[str, str]:
        """Return the color dict for the active theme."""
        return _THEMES[self._current].COLORS

    def apply(self, theme_name: str, app: QApplication | None = None) -> None:
        """Apply *theme_name* to the QApplication (palette + global QSS).

        If *app* is None, QApplication.instance() is used.
        Emits theme_changed so every widget can update its own QSS.
        """
        name = theme_name.lower()
        if name not in _THEMES:
            logger.warning(f"Unknown theme {name!r}, falling back to dark")
            name = _DEFAULT_THEME

        _app = app or QApplication.instance()
        if _app is None:
            logger.error("ThemeManager.apply called before QApplication exists")
            return

        module = _THEMES[name]
        _app.setPalette(module.palette())
        _app.setStyleSheet(module.global_qss())
        self._current = name
        logger.info(f"Theme applied: {name}")
        self.theme_changed.emit(name)

    def color(self, key: str) -> str:
        """Return a single color hex string for the active theme."""
        return _THEMES[self._current].COLORS[key]
