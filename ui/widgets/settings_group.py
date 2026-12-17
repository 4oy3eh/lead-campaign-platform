#!/usr/bin/env python3
"""Building blocks for a settings group, so scope and styling come from one place.

Two settings surfaces grew independently. The Company tab styles its hint
labels with the same eight-times-copied stylesheet string and its Save buttons
green; the Settings tab uses three different hint variants and blue buttons.
Neither says whose a setting is, except in five hand-written sentences added
one at a time as someone noticed the ambiguity.

This module holds the pieces those should be built from:

* :func:`hint_label` — the small explanatory line under a field.
* :func:`save_button` — the one Save style.
* :func:`save_settings` — writes config.json and tells the user when that fails.
* :class:`SettingsGroup` — a group box that states its scope in its title.

**Scope** is the thing the UI kept failing to say. Three exist:

=================  =========================================================
:data:`ALL_FIRMS`  stored in ``config.json``, applies to every profile
:data:`THIS_FIRM`  stored in ``profiles/<name>/``, applies to the selected one
:data:`BULK`       per-firm data edited for every firm at once (the AI matrix,
                   the profile Excel round-trip)
=================  =========================================================

A group that shows an **override** of an app-wide value is :data:`THIS_FIRM`,
and its field should carry the inherited value as its placeholder — see
:mod:`ui.widgets.scoped_field`, because "empty" there means "follow the global
setting", never "nothing at all".
"""

from __future__ import annotations

from typing import Optional

from PyQt6.QtWidgets import (
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QPushButton,
    QWidget,
)

from config_manager import ConfigManager
from shared.i18n import tr
from shared.i18n_keys import K
from ui.theme import ThemeManager

__all__ = [
    "ALL_FIRMS",
    "THIS_FIRM",
    "BULK",
    "SCOPE_KEYS",
    "SettingsGroup",
    "hint_label",
    "save_button",
    "save_settings",
    "scope_suffix",
]

#: Stored in config.json; changing it changes it for every profile.
ALL_FIRMS = "all_firms"
#: Stored in the selected profile's directory.
THIS_FIRM = "this_firm"
#: Per-firm data, edited for every firm at once.
BULK = "bulk"

#: i18n key per scope, so the wording is translated once rather than written
#: into each group's title by hand.
SCOPE_KEYS = {
    ALL_FIRMS: K.settings.scope_all_firms,
    THIS_FIRM: K.settings.scope_this_firm,
    BULK: K.settings.scope_bulk,
}


def scope_suffix(scope: Optional[str]) -> str:
    """Return the ' — <scope>' suffix for a group title, or '' for no scope.

    Args:
        scope: One of :data:`ALL_FIRMS`, :data:`THIS_FIRM`, :data:`BULK`, or
            None when a group's scope is obvious from where it sits.

    Returns:
        The suffix including its separator, ready to append to a title.
    """
    if scope not in SCOPE_KEYS:
        return ""
    return f" — {tr(SCOPE_KEYS[scope])}"


def hint_label(text: str = "", parent: Optional[QWidget] = None) -> QLabel:
    """Return the small explanatory line that goes under a field.

    One definition instead of the same stylesheet string written out at every
    call site, where it had already drifted into three variants.

    Args:
        text: Initial text; usually set again by the tab's ``retranslate``.
        parent: Optional parent widget.

    Returns:
        A word-wrapped QLabel in the placeholder colour at 11px.
    """
    label = QLabel(text, parent)
    label.setWordWrap(True)
    label.setStyleSheet(
        f"color: {ThemeManager.instance().color('text_placeholder')}; font-size: 11px;"
    )
    return label


def save_button(parent: Optional[QWidget] = None) -> QPushButton:
    """Return a Save button in the one Save style.

    Args:
        parent: Optional parent widget.

    Returns:
        A QPushButton; the caller sets its text in ``retranslate``.
    """
    button = QPushButton(parent)
    button.setStyleSheet(
        "background-color: #4CAF50; color: white; "
        "font-weight: bold; padding: 6px 20px; border-radius: 4px;"
    )
    return button


def save_settings(parent: QWidget, config: ConfigManager, quiet: bool = False) -> bool:
    """Save config.json; when that fails, tell the user.

    Call it last: the message blocks until it is closed, while the changed
    settings are already in effect.

    Args:
        parent: Parent of the message.
        config: The app's settings.
        quiet: Do not show the message.

    Returns:
        True when the file was saved.
    """
    saved = config.save()
    if not saved and not quiet:
        QMessageBox.critical(parent, tr(K.settings.save_failed), tr(K.settings.switch_not_saved))
    return saved


class SettingsGroup(QGroupBox):
    """A group box that says whose settings it holds.

    The title is assembled from a base title and the scope, so a reader never
    has to infer scope from which tab they are on — which was wrong in both
    directions: the global Gemini box sat on the per-firm Company tab, and the
    per-firm AI matrix on the app-wide Settings tab.

    Args:
        scope: One of :data:`ALL_FIRMS`, :data:`THIS_FIRM`, :data:`BULK`, or
            None to render a plain title.
        parent: Optional parent widget.
    """

    def __init__(self, scope: Optional[str] = None, parent: Optional[QWidget] = None):
        super().__init__(parent)
        self._scope = scope
        self._base_title = ""

    @property
    def scope(self) -> Optional[str]:
        return self._scope

    def set_scope(self, scope: Optional[str]) -> None:
        """Change the scope and re-render the title."""
        self._scope = scope
        self.retitle(self._base_title)

    def retitle(self, title: str) -> None:
        """Set the title, appending the scope. Call from ``retranslate``.

        Args:
            title: The group's own title, emoji included, without any scope.
        """
        self._base_title = title
        super().setTitle(f"{title}{scope_suffix(self._scope)}")


def save_row(button: QPushButton) -> QHBoxLayout:
    """Return a right-aligned row holding *button*.

    Args:
        button: The button to place at the right edge.

    Returns:
        A QHBoxLayout with a stretch before the button.
    """
    row = QHBoxLayout()
    row.addStretch()
    row.addWidget(button)
    return row
