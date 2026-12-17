#!/usr/bin/env python3
"""Unit tests for main-text extraction.

Offline against the fixtures in ``test/fixtures/sites/``. The two failure
branches of :func:`extract_main_text` — trafilatura returning nothing and
trafilatura raising — are driven with monkeypatch rather than a contrived
fixture: trafilatura 2.2 finds text in almost any markup, so a fixture built
to defeat it would be testing the fixture, not the code.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from enrichment.site_extractor import content as content_module  # noqa: E402
from enrichment.site_extractor.content import (  # noqa: E402
    body_text_fallback,
    cap_words,
    extract_main_text,
)

FIXTURES = Path(__file__).parent / "fixtures" / "sites"
BASE_URL = "https://www.example.de/"


def load(name: str) -> str:
    """Return the text of a site fixture.

    Args:
        name: File name inside ``test/fixtures/sites``.

    Returns:
        Decoded fixture source.
    """
    return (FIXTURES / name).read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# extract_main_text — the happy path is boilerplate removal
# ---------------------------------------------------------------------------

def test_keeps_the_business_prose() -> None:
    text = extract_main_text(load("normal_gmbh.html"), BASE_URL)

    assert "elektrotechnische Anlagen" in text
    assert "Photovoltaikanlagen" in text
    assert "Gebäudeautomation nach KNX-Standard" in text


@pytest.mark.parametrize("chrome", [
    "Startseite", "Referenzen", "Datenschutz", "AGB", "Handwerkskammer", "Nach oben",
])
def test_drops_navigation_and_footer_chrome(chrome: str) -> None:
    """The whole point of the module: keep the prose, drop the furniture."""
    text = extract_main_text(load("normal_gmbh.html"), BASE_URL)

    assert chrome not in text


def test_keeps_list_items_as_separate_lines() -> None:
    """Service lists are the densest signal on a German SMB site."""
    text = extract_main_text(load("normal_gmbh.html"), BASE_URL)

    assert "- Ladesäulen und Wallboxen" in text


def test_preserves_umlauts() -> None:
    text = extract_main_text(load("normal_gmbh.html"), BASE_URL)

    assert "Ã¤" not in text and "�" not in text
    assert "Prüfungen" in text


def test_normalises_whitespace() -> None:
    text = extract_main_text(load("normal_gmbh.html"), BASE_URL)

    assert "\n\n\n" not in text
    assert text == text.strip()
    assert not any(line != line.rstrip() for line in text.splitlines())


def test_accessibility_skip_links_are_dropped(monkeypatch) -> None:
    """Markup for screen readers, never content.

    A Verband homepage extracted to 38 words of which two were
    "Skip to main content" and "Skip to page footer".
    """
    raw = (
        "        Skip to main content\n"
        "Rein in die Zukunft\n"
        "        Skip to page footer\n"
        "Zum Inhalt springen\n"
    )
    monkeypatch.setattr(content_module.trafilatura, "extract", lambda *a, **k: raw)

    text = extract_main_text("<p>x</p>")

    assert text == "Rein in die Zukunft"


def test_leading_indentation_is_stripped(monkeypatch) -> None:
    """Templating engines emit the same heading twice, once indented.

    While the whitespace survives the two copies are different strings, so
    the duplicate is invisible to every downstream measure of repetition.
    """
    raw = "Rein in die Zukunft\n\n            Rein in die Zukunft"
    monkeypatch.setattr(content_module.trafilatura, "extract", lambda *a, **k: raw)

    text = extract_main_text("<p>x</p>")

    assert text.splitlines() == [
        "Rein in die Zukunft", "", "Rein in die Zukunft",
    ]


@pytest.mark.parametrize("html", ["", "   ", "\n\t "])
def test_empty_input_yields_empty_output(html: str) -> None:
    assert extract_main_text(html, BASE_URL) == ""


def test_js_shell_yields_only_its_enable_javascript_notice() -> None:
    """A JS shell has no business text — only the noscript notice.

    Measured, not assumed: in trafilatura's default balance the shell returns
    the "Bitte aktivieren Sie JavaScript" line rather than nothing. That is
    below any useful signal threshold, and it is a phrase the junk detector in
    assemble.py can key on.
    """
    text = extract_main_text(load("spa_shell.html"), BASE_URL)

    assert "JavaScript" in text
    assert len(text.split()) < 15


def test_url_is_optional() -> None:
    assert extract_main_text(load("normal_gmbh.html")) != ""


# ---------------------------------------------------------------------------
# extract_main_text — failure branches
# ---------------------------------------------------------------------------

def test_falls_back_to_body_text_when_trafilatura_finds_nothing(monkeypatch) -> None:
    monkeypatch.setattr(content_module.trafilatura, "extract", lambda *a, **k: None)

    text = extract_main_text(load("normal_gmbh.html"), BASE_URL)

    assert "elektrotechnische Anlagen" in text
    # The fallback is the raw body, so the chrome comes back with it.
    assert "Startseite" in text


def test_falls_back_when_trafilatura_raises(monkeypatch) -> None:
    """A third-party parser blowing up must not abort a 1.2M-row crawl."""
    def boom(*_args, **_kwargs):
        raise RuntimeError("lxml exploded")

    monkeypatch.setattr(content_module.trafilatura, "extract", boom)

    assert "elektrotechnische Anlagen" in extract_main_text(load("normal_gmbh.html"))


def test_blank_result_is_treated_as_no_result(monkeypatch) -> None:
    monkeypatch.setattr(content_module.trafilatura, "extract", lambda *a, **k: "   \n ")

    assert "elektrotechnische Anlagen" in extract_main_text(load("normal_gmbh.html"))


def test_the_page_is_parsed_whole(monkeypatch) -> None:
    """Regression: an input cap silently destroyed a large Verband site.

    At 1 MB of source the cut landed inside an unclosed element, the parser
    swallowed everything after it, and a page with 2,978 words of body text
    extracted to nothing — from the fallback too, since the truncated source
    was handed to both. Truncating was not even faster.
    """
    seen: dict[str, int] = {}

    def capture(source, *_args, **_kwargs):
        seen["length"] = len(source)
        return "ok"

    monkeypatch.setattr(content_module.trafilatura, "extract", capture)
    html = "<p>x</p>" + "y" * 900_000
    extract_main_text(html)

    assert seen["length"] == len(html)


def test_the_fallback_also_receives_the_whole_page(monkeypatch) -> None:
    """Both paths must see the same complete source."""
    monkeypatch.setattr(content_module.trafilatura, "extract", lambda *a, **k: None)
    sentence = "Wir fertigen Bauteile aus Edelstahl. "
    html = f"<html><body><p>{sentence * 4_000}</p></body></html>"

    assert len(extract_main_text(html).split()) == 4_000 * len(sentence.split())


# ---------------------------------------------------------------------------
# body_text_fallback
# ---------------------------------------------------------------------------

def test_fallback_returns_visible_text_without_scripts() -> None:
    text = body_text_fallback(load("normal_gmbh.html"))

    assert "Photovoltaikanlagen" in text
    assert "gtm-1234" not in text


def test_fallback_on_a_page_without_text() -> None:
    assert body_text_fallback(load("spa_shell.html")) == ""


# ---------------------------------------------------------------------------
# cap_words
# ---------------------------------------------------------------------------

def test_cap_words_leaves_short_text_untouched() -> None:
    text = "Maler- und Lackierarbeiten in Musterstadt"

    assert cap_words(text, 800) == text


def test_cap_words_truncates_to_the_limit() -> None:
    capped = cap_words(" ".join(str(n) for n in range(100)), 10)

    assert capped.split() == [str(n) for n in range(10)]


@pytest.mark.parametrize("limit", [0, -1])
def test_cap_words_rejects_a_nonpositive_limit(limit: int) -> None:
    assert cap_words("etwas Text", limit) == ""
