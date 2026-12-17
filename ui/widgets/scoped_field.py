#!/usr/bin/env python3
"""An override field that says what it inherits.

A per-firm field that overrides an app-wide setting means "follow the global
setting" when it is empty — never "nothing at all". Left to itself an empty box
says the opposite, so the inherited value goes into the placeholder.

The app got this right twice, by hand, in two unrelated methods that computed
the same thing in two different ways. This is that pattern, once, resolving the
app layer through :mod:`shared.campaign_settings` so the field and the send
path can never disagree about what the firm would actually inherit.

``ui.widgets.settings_group`` holds the rest of a settings group: the scope in
the title, the hint line, the Save button.
"""

from __future__ import annotations

from typing import Any, Callable, Optional

from PyQt6.QtWidgets import QLineEdit, QPushButton, QWidget

from shared.i18n import get_i18n
from shared.scoped_setting import ScopedSetting

__all__ = ["inherited_text", "show_inherited", "use_global_button"]


def inherited_text(
    setting: ScopedSetting,
    config: Any,
    *,
    format_value: Optional[Callable[[Any], str]] = None,
) -> str:
    """Return what an empty override of *setting* would resolve to, as text.

    Only the app layer is consulted: the firm's own answer is what the field
    itself holds, so asking for it here would echo the user's input back as
    the thing they inherit.

    Args:
        setting: The declaration from :mod:`shared.campaign_settings`.
        config: The app's ConfigManager.
        format_value: Renders the resolved value; ``str`` by default, but a
            list setting wants ``", ".join``.

    Returns:
        The inherited value as display text; empty when there is none.
    """
    raw = setting.resolve(config=config.settings)
    if not raw:
        return ""
    return (format_value or str)(raw)


def show_inherited(
    field: QLineEdit,
    setting: ScopedSetting,
    config: Any,
    *,
    key: str,
    empty_key: Optional[str] = None,
    format_value: Optional[Callable[[Any], str]] = None,
) -> str:
    """Put the inherited value into *field*'s placeholder.

    Args:
        field: The per-firm override input.
        setting: The declaration from :mod:`shared.campaign_settings`.
        config: The app's ConfigManager.
        key: i18n key of the "inherited …" wording; it must contain
            ``{value}`` or be a ``.format``-style template the caller's
            translation already uses.
        empty_key: i18n key used when there is nothing to inherit — a plain
            example address, say. Without it the placeholder stays empty.
        format_value: Passed to :func:`inherited_text`.

    Returns:
        The placeholder that was set, so callers can assert on it.
    """
    i18n = get_i18n()
    value = inherited_text(setting, config, format_value=format_value)
    if value:
        text = i18n.t(key).replace("{value}", value)
    elif empty_key:
        text = i18n.t(empty_key)
    else:
        text = ""
    field.setPlaceholderText(text)
    return text


def use_global_button(field: QLineEdit, parent: Optional[QWidget] = None) -> QPushButton:
    """Return a button that clears *field*, i.e. hands it back to the app layer.

    Args:
        field: The override input to clear.
        parent: Optional parent widget.

    Returns:
        A QPushButton; the caller sets its text in ``retranslate``.
    """
    button = QPushButton(parent)
    button.clicked.connect(field.clear)
    return button
