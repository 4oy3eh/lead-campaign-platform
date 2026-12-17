#!/usr/bin/env python3
"""The shared pieces a settings group is built from.

Two settings surfaces grew independently: the Company tab copied the same hint
stylesheet eight times, the Settings tab used three variants, and neither said
whose a setting was except in five sentences written by hand as someone noticed
the ambiguity. Worse, an override field left empty reads as "nothing at all"
when it actually means "follow the global setting" — the app got that right
twice, in two unrelated methods that computed the same thing two ways.

Run: python -m pytest test/test_settings_widgets.py -v
"""

import os
import sys
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest  # noqa: E402

QtWidgets = pytest.importorskip("PyQt6.QtWidgets")

from shared.app_config import AppConfig  # noqa: E402 -- needs the sys.path insert above
from shared.campaign_settings import KI_INTRO_PHRASE, SILENT_BCC  # noqa: E402
from shared.i18n import get_i18n  # noqa: E402
from shared.i18n_keys import K  # noqa: E402 -- needs the sys.path insert above
from shared.ki_intro import DEFAULT_KI_INTRO  # noqa: E402
from ui.widgets.scoped_field import (  # noqa: E402
    inherited_text,
    show_inherited,
    use_global_button,
)
from ui.widgets.settings_group import (  # noqa: E402
    ALL_FIRMS,
    BULK,
    THIS_FIRM,
    SettingsGroup,
    hint_label,
    save_button,
    save_row,
    scope_suffix,
)

_APP = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

APP_CONFIG = SimpleNamespace(settings=AppConfig.model_validate({
    "monitoring": {"silent_bcc": ["pc@mxmuster.de", "kontrolle@mxmuster.de"]},
    "gemini": {"intro_phrase": "Laut Webseite"},
}))
NOTHING_SAVED = SimpleNamespace(settings=AppConfig())


@pytest.fixture(autouse=True)
def _english():
    """Pin the language: these assert on wording."""
    i18n = get_i18n()
    previous = i18n.current_language if hasattr(i18n, "current_language") else "en"
    i18n.set_language("en")
    yield
    try:
        i18n.set_language(previous)
    except Exception:
        i18n.set_language("en")


# ============================================================================
# What an empty override inherits
# ============================================================================

def test_inherited_text_reads_the_app_layer():
    assert inherited_text(KI_INTRO_PHRASE, APP_CONFIG) == "Laut Webseite"


def test_inherited_text_formats_a_list():
    text = inherited_text(SILENT_BCC, APP_CONFIG, format_value=", ".join)
    assert text == "pc@mxmuster.de, kontrolle@mxmuster.de"


def test_inherited_text_never_echoes_the_firms_own_answer():
    """The field already holds the firm's answer; showing it as the thing the
    field inherits would be a loop."""
    assert inherited_text(KI_INTRO_PHRASE, NOTHING_SAVED) == DEFAULT_KI_INTRO


def test_show_inherited_puts_it_in_the_placeholder():
    field = QtWidgets.QLineEdit()
    text = show_inherited(field, KI_INTRO_PHRASE, APP_CONFIG,
                          key=K.company.ki_intro_profile_ph)

    assert text == "Global: Laut Webseite"
    assert field.placeholderText() == text
    assert field.text() == "", "the placeholder must not become a value"


def test_show_inherited_falls_back_when_there_is_nothing_to_inherit():
    field = QtWidgets.QLineEdit()
    text = show_inherited(field, SILENT_BCC, NOTHING_SAVED,
                          key=K.company.silent_bcc_inherited,
                          empty_key=K.settings.silent_bcc_ph,
                          format_value=", ".join)

    assert "Inherited" not in text
    assert field.placeholderText() == text


def test_use_global_button_hands_the_field_back_to_the_app_layer():
    field = QtWidgets.QLineEdit("Laut Webseite")
    button = use_global_button(field)
    button.click()
    assert field.text() == ""


# ============================================================================
# Scope
# ============================================================================

@pytest.mark.parametrize("scope", [ALL_FIRMS, THIS_FIRM, BULK])
def test_every_scope_renders_a_suffix(scope):
    suffix = scope_suffix(scope)
    assert suffix.startswith(" — ") and len(suffix) > 4


def test_no_scope_renders_nothing():
    assert scope_suffix(None) == ""
    assert scope_suffix("invented") == ""


def test_the_three_scopes_read_differently():
    """A badge that says the same for every scope says nothing."""
    assert len({scope_suffix(s) for s in (ALL_FIRMS, THIS_FIRM, BULK)}) == 3


def test_a_group_states_its_scope_in_its_title():
    group = SettingsGroup(ALL_FIRMS)
    group.retitle("\U0001f916 Gemini AI")

    assert group.title().startswith("\U0001f916 Gemini AI — ")
    assert "all firms" in group.title()


def test_a_group_without_a_scope_keeps_a_plain_title():
    group = SettingsGroup()
    group.retitle("\U0001f4c4 PDF")
    assert group.title() == "\U0001f4c4 PDF"


def test_changing_the_scope_re_renders_the_title():
    group = SettingsGroup(ALL_FIRMS)
    group.retitle("KI-Text")
    group.set_scope(THIS_FIRM)

    assert "this firm" in group.title()
    assert group.title().startswith("KI-Text — ")


def test_retitling_does_not_accumulate_suffixes():
    group = SettingsGroup(THIS_FIRM)
    group.retitle("SMTP")
    group.retitle("SMTP")
    assert group.title().count("—") == 1


# ============================================================================
# The rest of a group
# ============================================================================

def test_a_hint_label_wraps_and_is_quiet():
    label = hint_label("some explanation")
    assert label.wordWrap() is True
    assert "font-size: 11px" in label.styleSheet()
    assert label.text() == "some explanation"


def test_save_buttons_share_one_style():
    """The two settings surfaces used to style theirs differently."""
    assert save_button().styleSheet() == save_button().styleSheet()
    assert "#4CAF50" in save_button().styleSheet()


def test_a_save_row_pushes_the_button_to_the_right():
    button = save_button()
    row = save_row(button)
    assert row.count() == 2
    assert row.itemAt(1).widget() is button
