"""Tests for the {ki_url_text:LANG} language-suffix feature.

Covers the three independent pieces:
  1. ki_text helpers — detection + language extraction + German aliases.
  2. TemplateEngine — both {ki_url_text} and {ki_url_text:LANG} resolve to the
     stored value (the suffix is a generation-time hint, not a render variable).
  3. The language-override prompt file exists and carries the {LANGUAGE} slot.
"""

from pathlib import Path

import pytest

from workers.ki_text import ki_language, is_german, uses_ki_token
from workers.template_engine import TemplateEngine


@pytest.mark.parametrize(
    ("content", "expected"),
    [
        ("im Rahmen … {ki_url_text}", True),
        ("text {ki_url_text:english} more", True),
        ("{ki_url_text: Russian }", True),
        ("no placeholder", False),
        ("", False),
        (None, False),
    ],
)
def test_detection(content: str | None, expected: bool) -> None:
    """uses_ki_token matches plain and suffixed tokens, ignores others."""
    assert uses_ki_token(content) is expected


@pytest.mark.parametrize(
    ("content", "expected"),
    [
        ("{ki_url_text}", None),
        ("{ki_url_text:english}", "english"),
        ("a {ki_url_text: Italian } b", "Italian"),
        ("plain text", None),
    ],
)
def test_language_extraction(content: str, expected: str | None) -> None:
    """ki_language returns the suffix language, or None for the default token."""
    assert ki_language(content) == expected


@pytest.mark.parametrize("lang", [None, "", "de", "deutsch", "German", "GERMANY"])
def test_german_aliases_use_the_default_prompt(lang: str | None) -> None:
    """is_german treats empty/None and German names as the default prompt."""
    assert is_german(lang)


@pytest.mark.parametrize("lang", ["english", "russian", "italian", "français"])
def test_foreign_languages_are_not_german(lang: str) -> None:
    """is_german rejects every non-German language name."""
    assert not is_german(lang)


@pytest.mark.parametrize(
    "template",
    [
        "A {ki_url_text} B",
        "A {ki_url_text:english} B",
        "A {ki_url_text: italian } B",
    ],
)
def test_engine_resolves_both_forms(template: str) -> None:
    """Both {ki_url_text} and {ki_url_text:LANG} render to the stored value."""
    engine = TemplateEngine()
    ctx = {"ki_url_text": "GENERATED PARAGRAPH"}
    assert engine.render(template, ctx) == "A GENERATED PARAGRAPH B"


def test_override_prompt_file() -> None:
    """The language-override prompt exists and contains the {LANGUAGE} slot."""
    path = Path(__file__).parent.parent / "prompts" / "ki_language_override.txt"
    assert path.exists(), f"missing {path}"
    assert "{LANGUAGE}" in path.read_text(encoding="utf-8")
