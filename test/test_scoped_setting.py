#!/usr/bin/env python3
"""Which layer answers a campaign setting, and what "unset" means for each.

The ladders this replaces were written out at every call site and had drifted:
``_resolve_pdf_dir`` existed three times, the ``silent_bcc`` fallback three
times, the Gemini key merge twice, and ``terminlink`` four ways with three
different policies — one of which put one firm's booking link into another
firm's letter.

These tests are the truth table. Each case below is a policy the old code
implemented somewhere, and getting any of them wrong is a defect that reaches
a real letter, so they are pinned by name rather than by a generic loop.

Run: python -m pytest test/test_scoped_setting.py -v
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest  # noqa: E402

from shared.campaign_settings import (  # noqa: E402
    DEFAULT_EMAIL_SUBJECT,
    EMAIL_SUBJECT,
    KI_INTRO_PHRASE,
    LEAD_MODE,
    PDF_COUNT,
    REGISTRY,
    SILENT_BCC,
    TERMINLINK,
)
from shared.ki_intro import DEFAULT_KI_INTRO  # noqa: E402
from shared.scoped_setting import (  # noqa: E402
    UNSET,
    ScopedSetting,
    absent_only,
    absent_or_falsy,
    absent_or_none,
)

#: A firm that has answered nothing itself.
BARE_PROFILE = {"campaign": {}, "smtp": {}}

#: The app layer, which for several settings is a mirror of whichever profile
#: the user happens to have selected — the reason some settings must never
#: consult it.
APP = {
    "campaign": {
        "pdf_count": 2,
        "lead_mode": "email_only",
        "email_subject": "ACTIVE PROFILE SUBJECT",
        "terminlink": "https://terminekalender.de/ACTIVE-PROFILE",
    },
    "monitoring": {"silent_bcc": ["pc@mxmuster.de"]},
    "gemini": {"intro_phrase": "Laut Webseite"},
}


# ============================================================================
# Precedence
# ============================================================================

def test_the_run_wins_over_the_firm():
    """A queued campaign keeps what it was created with."""
    profile = {"campaign": {"email_subject": "FIRM"}}
    assert EMAIL_SUBJECT.resolve(
        run={"email_subject": "RUN"}, profile=profile, config=APP) == "RUN"


def test_the_firm_wins_over_the_app():
    profile = {"campaign": {"lead_mode": "website"}}
    assert LEAD_MODE.resolve(run={}, profile=profile, config=APP) == "website"


def test_the_default_answers_when_nobody_else_does():
    assert EMAIL_SUBJECT.resolve(
        run={}, profile=BARE_PROFILE, config=APP) == DEFAULT_EMAIL_SUBJECT


def test_layer_of_names_who_answered():
    profile = {"campaign": {"email_subject": "FIRM"}}
    assert EMAIL_SUBJECT.layer_of(run={"email_subject": "R"}, profile=profile) == "run"
    assert EMAIL_SUBJECT.layer_of(run={}, profile=profile) == "firm"
    assert EMAIL_SUBJECT.layer_of(run={}, profile=BARE_PROFILE) == "default"
    assert SILENT_BCC.layer_of(profile=BARE_PROFILE, config=APP) == "app"


# ============================================================================
# terminlink — key presence, because an empty link is a real answer
# ============================================================================

def test_a_firm_with_an_empty_terminlink_gets_no_link():
    """The bug this policy exists for: on a truthiness ladder the empty string
    fell through to the app layer, which holds the ACTIVE profile's link."""
    profile = {"campaign": {"terminlink": ""}}
    assert TERMINLINK.resolve(run={}, profile=profile, config=APP) == ""


def test_an_empty_terminlink_frozen_in_the_run_also_wins():
    assert TERMINLINK.resolve(
        run={"terminlink": ""}, profile={"campaign": {"terminlink": "x"}}) == ""


def test_a_firm_without_the_key_at_all_falls_through():
    assert TERMINLINK.resolve(run={}, profile=BARE_PROFILE, config=APP) == ""


def test_terminlink_never_consults_the_app_layer():
    """A booking link belongs to the firm that sends the letter."""
    assert TERMINLINK.config_path is None


def test_email_subject_never_consults_the_app_layer():
    assert EMAIL_SUBJECT.config_path is None
    assert EMAIL_SUBJECT.resolve(
        run={}, profile=BARE_PROFILE, config=APP) == DEFAULT_EMAIL_SUBJECT


# ============================================================================
# pdf_count — is-None, because zero means "attach none"
# ============================================================================

@pytest.mark.parametrize("layer,payload", [
    ("run", {"run": {"pdf_count": 0}, "profile": {"campaign": {"pdf_count": 2}}}),
    ("firm", {"run": {}, "profile": {"campaign": {"pdf_count": 0}}}),
])
def test_zero_pdfs_is_an_answer_not_a_gap(layer, payload):
    """On a truthiness ladder 0 fell through to the firm's default of two,
    and the firm got letters it had asked not to send."""
    assert PDF_COUNT.resolve(config=APP, **payload) == 0


def test_a_null_pdf_count_falls_through():
    assert PDF_COUNT.resolve(
        run={"pdf_count": None}, profile={"campaign": {"pdf_count": 1}}) == 1


def test_pdf_count_reaches_the_app_default():
    assert PDF_COUNT.resolve(run={}, profile=BARE_PROFILE, config=APP) == 2


# ============================================================================
# lead_mode — normalised, never trusted
# ============================================================================

def test_a_corrupt_lead_mode_degrades_to_the_strict_default():
    """normalize never raises and never guesses: a bad value can only ever be
    more careful than the user asked for."""
    assert LEAD_MODE.resolve(run={"lead_mode": "nonsense"}, profile=BARE_PROFILE) == "website"


def test_lead_mode_is_read_from_the_firm_over_the_app():
    profile = {"campaign": {"lead_mode": "website"}}
    assert LEAD_MODE.resolve(run={}, profile=profile, config=APP) == "website"
    assert LEAD_MODE.resolve(run={}, profile=BARE_PROFILE, config=APP) == "email_only"


# ============================================================================
# silent_bcc, gemini key, ki intro — a firm value overrides an app value
# ============================================================================

def test_an_empty_firm_bcc_list_inherits_the_app_one():
    profile = {"smtp": {"silent_bcc": []}}
    assert SILENT_BCC.resolve(profile=profile, config=APP) == ["pc@mxmuster.de"]


def test_a_firm_bcc_list_overrides_and_is_normalised():
    """normalize_bcc is the single parser: splitting on ',' alone turned
    'a@x.de; b@x.de' into one bogus address."""
    profile = {"smtp": {"silent_bcc": "a@x.de; b@x.de"}}
    assert SILENT_BCC.resolve(profile=profile, config=APP) == ["a@x.de", "b@x.de"]


def test_a_blank_ki_intro_falls_back_to_the_built_in_phrase():
    assert KI_INTRO_PHRASE.resolve(profile={"ki_intro_phrase": "   "}) == DEFAULT_KI_INTRO
    assert KI_INTRO_PHRASE.resolve(
        profile={"ki_intro_phrase": " Laut Webseite "}, config=APP) == "Laut Webseite"


# ============================================================================
# The mechanism itself
# ============================================================================

def test_an_absent_layer_is_simply_skipped():
    """Callers pass only the layers they have."""
    assert EMAIL_SUBJECT.resolve() == DEFAULT_EMAIL_SUBJECT
    assert LEAD_MODE.resolve(config=APP) == "email_only"


def test_a_missing_nested_key_does_not_raise():
    assert LEAD_MODE.resolve(profile={"campaign": "not a dict"}, config=APP) == "email_only"
    assert LEAD_MODE.resolve(profile={}, config={}) == "website"


@pytest.mark.parametrize("value,only,none,falsy", [
    (UNSET, True, True, True),
    (None, False, True, True),
    ("", False, False, True),
    (0, False, False, True),
    ([], False, False, True),
    ("x", False, False, False),
    (2, False, False, False),
])
def test_the_three_unset_policies(value, only, none, falsy):
    assert absent_only(value) is only
    assert absent_or_none(value) is none
    assert absent_or_falsy(value) is falsy


def test_unset_is_a_singleton_distinct_from_none():
    from shared.scoped_setting import _Unset

    assert _Unset() is UNSET
    assert UNSET is not None
    assert not UNSET


# ============================================================================
# The registry
# ============================================================================

def test_every_registered_setting_is_reachable_by_name():
    for setting in REGISTRY:
        assert REGISTRY[setting.name] is setting
        assert setting.name in REGISTRY


def test_every_registered_setting_names_at_least_one_layer():
    """A setting no layer can answer is a typo, not a setting."""
    for setting in REGISTRY:
        assert (setting.run_key or setting.profile_path or setting.config_path), setting.name


def test_a_setting_resolves_with_no_layers_at_all():
    """Every default must survive being the only answer."""
    for setting in REGISTRY:
        assert setting.resolve() == setting.normalize(setting.default), setting.name
        assert setting.layer_of() == "default", setting.name


def test_settings_are_frozen():
    """They are declarations, not state."""
    with pytest.raises(Exception):
        EMAIL_SUBJECT.default = "changed"


def test_a_setting_with_no_config_path_ignores_the_app_layer():
    s = ScopedSetting(name="t", default="fallback", profile_path=("a",))
    assert s.resolve(profile={}, config={"a": "app"}) == "fallback"
