#!/usr/bin/env python3
"""Tests for the configurable KI-Text opening phrase.

The phrase the AI paragraph starts with used to be hard-coded in four places.
It is now one setting (``gemini.intro_phrase``, overridable per profile) that
reaches Gemini through the prompt. These tests cover:

  1. shared.ki_intro helpers - resolution, default detection, accepted starts.
  2. PersonalizationValidator - honours the configured phrase, and skips the
     opening check entirely when it is None (foreign-language paragraphs).
  3. Prompt assembly - a default install produces the old prompt unchanged,
     a custom phrase substitutes {KI_INTRO} and appends the override block.
  4. The override prompt file exists and carries the {INTRO_PHRASE} slot.

Run: python -m pytest test/test_ki_intro.py -v
"""

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

from shared.ki_intro import (  # noqa: E402
    DEFAULT_KI_INTRO,
    is_default_intro,
    resolve_intro_phrase,
    valid_starts,
)
from workers.validation import PersonalizationValidator  # noqa: E402

PROMPTS = Path(__file__).parent.parent / "prompts"

CUSTOM = "Laut Webseite"

# A 60-90 word paragraph that clears every other validator rule, so only the
# opening decides the outcome.
_BODY = (
    "die Firma Muster seit 1927 Holzfenster und Haustueren in eigener "
    "Fertigung herstellt. Neben dem Fensterbau umfasst das Angebot auch "
    "Wintergaerten, Rollaeden und passende Beschattungssysteme fuer "
    "Gewerbekunden. Besonders hervorzuheben ist die eigene Lackiererei am "
    "Standort Plauen, in der saemtliche Oberflaechen bearbeitet werden. "
    "Durch die Kombination aus Fertigung und Montage betreut die Firma "
    "Bauvorhaben im gesamten Vogtland von der Planung bis zur Abnahme der "
    "fertigen Elemente vor Ort beim Kunden."
)
DEFAULT_TEXT = f"{DEFAULT_KI_INTRO} {_BODY}"
CUSTOM_TEXT = f"{CUSTOM} stellt {_BODY}"


# ============================================================================
# 1. shared.ki_intro helpers
# ============================================================================

@pytest.mark.parametrize(
    "config",
    [None, {}, {"intro_phrase": ""}, {"intro_phrase": "   "},
     {"intro_phrase": None}, {"intro_phrase": 42}],
)
def test_unset_phrase_falls_back_to_the_default(config):
    """Anything blank, missing or not a string means 'not configured'."""
    assert resolve_intro_phrase(config) == DEFAULT_KI_INTRO


def test_a_configured_phrase_is_returned_stripped():
    assert resolve_intro_phrase({"intro_phrase": f"  {CUSTOM}  "}) == CUSTOM


def test_is_default_intro_recognises_the_built_in_phrase():
    assert is_default_intro(None)
    assert is_default_intro(DEFAULT_KI_INTRO)
    assert is_default_intro(f" {DEFAULT_KI_INTRO} ")
    assert not is_default_intro(CUSTOM)


def test_the_default_phrase_keeps_the_old_lenient_start():
    """The variant without the leading word, which the model sometimes emits."""
    assert valid_starts(DEFAULT_KI_INTRO) == [
        "Aus Ihrer Webseite entnehmen wir, dass",
        "Ihrer Webseite entnehmen wir, dass",
    ]


def test_a_short_phrase_gets_no_useless_lenient_variant():
    """Dropping the first word would leave a noun that matches almost anything."""
    assert valid_starts(CUSTOM) == [CUSTOM]


def test_a_long_custom_phrase_still_gets_a_lenient_variant():
    phrase = "Laut Ihrer Webseite verstehen wir, dass"
    assert valid_starts(phrase) == [phrase, "Ihrer Webseite verstehen wir, dass"]


# ============================================================================
# 2. Validator
# ============================================================================

def test_the_validator_defaults_to_the_built_in_phrase():
    assert PersonalizationValidator().validate(DEFAULT_TEXT).valid


def test_the_validator_accepts_the_configured_phrase():
    validator = PersonalizationValidator(intro_phrase=CUSTOM)
    assert validator.validate(CUSTOM_TEXT).valid


def test_the_old_opening_is_rejected_once_the_phrase_changed():
    result = PersonalizationValidator(intro_phrase=CUSTOM).validate(DEFAULT_TEXT)
    assert not result.valid
    assert any("WRONG_START" in issue for issue in result.issues)
    # The message names the phrase that IS expected, not a frozen literal.
    assert any(CUSTOM in issue for issue in result.issues)


def test_no_phrase_skips_the_opening_check():
    """A {ki_url_text:LANG} paragraph opens in a translated language."""
    english = "From your website we gather that " + _BODY
    result = PersonalizationValidator(intro_phrase=None).validate(english)
    assert not any("WRONG_START" in issue for issue in result.issues)


def test_the_class_constant_still_mirrors_the_default():
    assert PersonalizationValidator.VALID_STARTS == valid_starts(DEFAULT_KI_INTRO)


# ============================================================================
# 3. Prompt assembly
# ============================================================================

WEBSITE = [{"url": "https://example.de", "text": "Wir fertigen Fenster."}]


#: One synthetic AI entry; nothing is sent.
_ENTRIES = {"entries": [{"api_key": "test-key-not-used", "model": "gemini-test-model"}]}


def _service(phrase=None):
    """Build a GeminiService without touching the network."""
    from workers.gemini_service import GeminiService

    gemini = {}
    if phrase is not None:
        gemini["intro_phrase"] = phrase
    return GeminiService({"gemini": gemini, "llm": _ENTRIES})


def test_a_default_install_builds_the_prompt_unchanged():
    """The regression guard: no token left over, no override block, and every
    rule site and worked example reading exactly as it always did."""
    prompt, _pages = _service()._build_prompt(WEBSITE)

    assert "{KI_INTRO}" not in prompt
    assert "INTRO OVERRIDE" not in prompt
    # 4 rule sites + 4 worked examples, exactly as before the change.
    assert prompt.count(DEFAULT_KI_INTRO) == 8
    for rule_site in (
        f'"{DEFAULT_KI_INTRO} [Firma] [konkrete Details',
        f'- "{DEFAULT_KI_INTRO}" (PFLICHT am Anfang)',
        f'"paragraph": "{DEFAULT_KI_INTRO}...",',
        f'Beginnt paragraph mit "{DEFAULT_KI_INTRO}"?',
    ):
        assert rule_site in prompt


def test_a_custom_phrase_replaces_the_rule_sites_and_appends_the_override():
    prompt, _pages = _service(CUSTOM)._build_prompt(WEBSITE)

    assert "{KI_INTRO}" not in prompt
    assert f'- "{CUSTOM}" (PFLICHT am Anfang)' in prompt
    assert f'Beginnt paragraph mit "{CUSTOM}"?' in prompt
    # The worked examples keep their real German wording on purpose.
    assert prompt.count(DEFAULT_KI_INTRO) == 4
    # The override block lands at the very end, where it outranks the examples.
    assert "INTRO OVERRIDE" in prompt
    assert f">>> {CUSTOM} <<<" in prompt
    assert prompt.index("INTRO OVERRIDE") > prompt.index("Website content:")


def test_the_language_override_follows_the_intro_override():
    """Both active: the language block has the last word, so the phrase is
    translated rather than pasted in German."""
    prompt, _pages = _service(CUSTOM)._build_prompt(WEBSITE, language="english")

    assert "INTRO OVERRIDE" in prompt
    assert "LANGUAGE OVERRIDE" in prompt
    assert prompt.index("LANGUAGE OVERRIDE") > prompt.index("INTRO OVERRIDE")
    # The language file's German sample line carries the configured phrase.
    assert f'Deutsch  : "{CUSTOM}' in prompt


def test_the_service_hands_its_phrase_to_its_validator():
    assert _service(CUSTOM).validator.valid_starts == [CUSTOM]


# ============================================================================
# 4. Prompt files on disk
# ============================================================================

def test_the_intro_override_file_exists_with_its_slot():
    text = (PROMPTS / "ki_intro_override.txt").read_text(encoding="utf-8")
    assert "{INTRO_PHRASE}" in text


def test_the_prompt_files_carry_the_ki_intro_token():
    personalization = (PROMPTS / "ki_personalization.txt").read_text(encoding="utf-8")
    language = (PROMPTS / "ki_language_override.txt").read_text(encoding="utf-8")
    # Four rule sites are tokenised; the four worked examples are not.
    assert personalization.count("{KI_INTRO}") == 4
    assert personalization.count(DEFAULT_KI_INTRO) == 4
    assert language.count("{KI_INTRO}") == 1


# ============================================================================
# 5. Per-profile override
# ============================================================================

def _run_config(profile_extra):
    """Build a run config, reusing the fixtures of the run-config test module."""
    from shared.campaign_run_config import build_campaign_run_config
    from test.test_campaign_run_config import (
        DATES,
        GLOBAL_CONFIG,
        PROFILE,
        FakeConfigManager,
        FakeProfileManager,
    )

    global_config = {
        **GLOBAL_CONFIG,
        "gemini": {**GLOBAL_CONFIG.get("gemini", {}),
                   "intro_phrase": DEFAULT_KI_INTRO},
    }
    return build_campaign_run_config(
        profile_name="Firma",
        profile_manager=FakeProfileManager({**PROFILE, **profile_extra}),
        config_manager=FakeConfigManager(global_config),
        campaign_settings={},
        campaign_dates=DATES,
        send_forms=False,
    )


def test_a_profile_without_an_override_follows_the_global_phrase():
    cfg = _run_config({})
    assert resolve_intro_phrase(cfg.gemini_config) == DEFAULT_KI_INTRO


def test_a_profile_override_beats_the_global_phrase():
    cfg = _run_config({"ki_intro_phrase": CUSTOM})
    assert resolve_intro_phrase(cfg.gemini_config) == CUSTOM


def test_a_profile_round_trips_its_override(tmp_path):
    """Save -> read -> clear, straight through profile.json on disk."""
    from shared.profile_manager import ProfileManager, ProfileStore

    mgr = ProfileManager(config=None, template_loader=None,
                         store=ProfileStore(tmp_path))

    # Never set: empty, so the caller falls back to the global phrase.
    assert mgr.get_ki_intro_phrase("Firma") == ""

    mgr.save_ki_intro_phrase("Firma", f"  {CUSTOM}  ")
    assert mgr.get_ki_intro_phrase("Firma") == CUSTOM
    on_disk = json.loads(
        (tmp_path / "Firma" / "profile.json").read_text(encoding="utf-8")
    )
    assert on_disk["ki_intro_phrase"] == CUSTOM

    # Emptied in the UI: the override is gone, the firm inherits again.
    mgr.save_ki_intro_phrase("Firma", "")
    assert mgr.get_ki_intro_phrase("Firma") == ""


def test_a_profile_override_reaches_the_prompt():
    """The whole chain: profile.json -> run config -> assembled prompt."""
    from workers.gemini_service import GeminiService

    cfg = _run_config({"ki_intro_phrase": CUSTOM})
    svc = GeminiService({"gemini": cfg.gemini_config, "llm": _ENTRIES})
    assert svc.intro_phrase == CUSTOM
    prompt, _pages = svc._build_prompt(WEBSITE)
    assert f'- "{CUSTOM}" (PFLICHT am Anfang)' in prompt
    assert f">>> {CUSTOM} <<<" in prompt
