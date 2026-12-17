#!/usr/bin/env python3
"""Unit tests for the site_extractor parsing core.

Offline only: every case runs against a saved HTML fixture in
``test/fixtures/sites/``, so the suite is deterministic and needs neither
network nor database. The fixtures mirror the site shapes that actually break
extraction on German SMB sites — a normal company site, a JS shell, a parked
domain, a page-builder site whose navigation lives in JavaScript, and a blog
whose article slugs impersonate the real navigation.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from enrichment.site_extractor.models import (  # noqa: E402
    ExtractConfig,
    TargetLinks,
)
from enrichment.site_extractor.parse import (  # noqa: E402
    discover_target_links,
    extract_js_links,
    parse_structure,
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
# parse_structure
# ---------------------------------------------------------------------------

def test_structure_reads_title_meta_and_jsonld() -> None:
    structure = parse_structure(load("normal_gmbh.html"))

    assert structure.title == "Brandts Elektrotechnik GmbH – Ihr Partner für Gebäudetechnik"
    assert structure.meta_description.startswith("Elektroinstallation, Photovoltaik")
    # name="description" wins over the og: variant present in the same head.
    assert "Ignoriert" not in structure.meta_description
    assert structure.jsonld_types == ("Organization", "LocalBusiness")


def test_structure_collects_headings_in_document_order() -> None:
    structure = parse_structure(load("normal_gmbh.html"))

    assert structure.headings[0] == "Elektrotechnik für Gewerbe und Industrie"
    assert "Unsere Schwerpunkte" in structure.headings
    assert "Zertifizierter Meisterbetrieb" in structure.headings


def test_structure_drops_script_and_style_from_body_text() -> None:
    structure = parse_structure(load("normal_gmbh.html"))

    assert "gtm-1234" not in structure.body_text
    assert ".hero" not in structure.body_text
    assert "Photovoltaikanlagen" in structure.body_text


def test_structure_preserves_umlauts() -> None:
    structure = parse_structure(load("normal_gmbh.html"))

    for text in (structure.title, structure.meta_description, structure.body_text):
        assert "Ã¤" not in text and "�" not in text
    assert "Gebäudetechnik" in structure.title
    assert "pflegebedürftige" in parse_structure(load("divi_js_nav.html")).body_text


def test_structure_normalises_whitespace() -> None:
    body = parse_structure(load("normal_gmbh.html")).body_text

    assert "  " not in body
    assert "\n" not in body


def test_title_meta_and_headings_are_single_line() -> None:
    """These three fields become one `FIELD: value` line each in the document.

    Pretty-printed source is common enough — a title broken over three lines
    with indentation — that leaving the newlines in would break the assembled
    format and pay tokens for indentation.
    """
    html = (
        "<html><head><title>\n   Brandts Elektrotechnik GmbH\n   Ihr Partner\n"
        '</title><meta name="description" content="Zeile eins\nund zwei">'
        "</head><body><h1>Kopf\n    zeile</h1></body></html>"
    )

    structure = parse_structure(html)

    assert structure.title == "Brandts Elektrotechnik GmbH Ihr Partner"
    assert structure.meta_description == "Zeile eins und zwei"
    assert structure.headings == ("Kopf zeile",)


def test_js_shell_carries_no_text_while_a_real_page_does() -> None:
    """The signal the gate reads: a JS shell has nothing, a real page has plenty."""
    shell = parse_structure(load("spa_shell.html"))
    real = parse_structure(load("normal_gmbh.html"))

    assert shell.word_count == 0
    assert real.word_count >= ExtractConfig().signal_threshold_words


def test_a_short_but_real_page_is_above_the_render_threshold() -> None:
    """The calibration hazard flagged when this module was written, now closed.

    The Divi fixture is a legitimate company homepage with a handful of
    sentences. Under the provisional 40-word default it would have been sent to
    a browser for nothing — measured on live data, that default escalated 2 of
    26 genuinely short sites. The render gate now has its own threshold, and
    this fixture sits above it.
    """
    structure = parse_structure(load("divi_js_nav.html"))

    assert structure.word_count > ExtractConfig().render_threshold_words
    assert "Grundpflege" in structure.body_text


def test_parked_domain_text_is_recognisable() -> None:
    """The junk detector downstream keys off this text, so it must survive."""
    structure = parse_structure(load("parked_domain.html"))

    assert "steht zum Verkauf" in structure.body_text


def test_missing_meta_description_is_empty_not_none() -> None:
    structure = parse_structure(load("onepager_no_targets.html"))

    assert structure.meta_description == ""
    assert structure.jsonld_types == ()


@pytest.mark.parametrize("html", ["", "   ", "<html", "<!DOCTYPE html><body>"])
def test_structure_never_raises_on_broken_markup(html: str) -> None:
    """One malformed page must not abort a 1.2M-row crawl."""
    structure = parse_structure(html)

    assert structure.title == ""
    assert structure.word_count == 0


# ---------------------------------------------------------------------------
# discover_target_links
# ---------------------------------------------------------------------------

def test_discovers_all_four_roles_on_a_normal_site() -> None:
    links = discover_target_links(load("normal_gmbh.html"), BASE_URL).by_role

    assert links["impressum"] == "https://www.example.de/impressum.html"
    assert links["leistungen"] == "https://www.example.de/leistungen/"
    assert links["ueber_uns"] == "https://www.example.de/ueber-uns/"
    assert links["kontakt"] == "https://www.example.de/kontakt/"


def test_offsite_and_dead_links_are_rejected() -> None:
    links = discover_target_links(load("normal_gmbh.html"), BASE_URL).by_role

    for url in links.values():
        assert url.startswith("https://www.example.de/")
        assert not url.startswith(("mailto:", "tel:"))
    assert not any("handwerkskammer" in url for url in links.values())


def test_real_navigation_beats_blog_slugs() -> None:
    """`/blog/unsere-leistungen-2019/` must never win over `/leistungen/`."""
    links = discover_target_links(load("blog_false_positive.html"), BASE_URL).by_role

    assert links["leistungen"] == "https://www.example.de/leistungen/"
    assert links["ueber_uns"] == "https://www.example.de/ueber-uns/"
    assert links["kontakt"] == "https://www.example.de/kontakt/"
    assert all("/blog/" not in url for url in links.values())


def test_javascript_navigation_is_recovered() -> None:
    """A Divi site has no <a href> at all — its menu lives in a JS array."""
    links = discover_target_links(load("divi_js_nav.html"), BASE_URL).by_role

    assert links["impressum"] == "https://www.example.de/impressum/"
    assert links["leistungen"] == "https://www.example.de/pflegeleistungen/"
    assert links["kontakt"] == "https://www.example.de/kontakt/"


def test_site_without_navigation_yields_nothing() -> None:
    links = discover_target_links(load("onepager_no_targets.html"), BASE_URL)

    assert links.by_role == {}


@pytest.mark.parametrize("href,expected", [
    ('<a href="//www.example.de/impressum">I</a>', "https://www.example.de/impressum"),
    ('<a href="//example.de/impressum">I</a>', "https://example.de/impressum"),
    ('<a href="/impressum#anschrift">I</a>', "https://www.example.de/impressum"),
    ('<a href="//fremde-firma.de/impressum">I</a>', None),
    ('<a href="javascript:void(0)">Impressum</a>', None),
    ('<a href="#impressum">Impressum</a>', None),
])
def test_url_resolution_rules(href: str, expected: str | None) -> None:
    """Protocol-relative, fragment and cross-host handling, in one table."""
    links = discover_target_links(f"<html><body>{href}</body></html>", BASE_URL)

    assert links.by_role.get("impressum") == expected


def test_in_page_anchors_are_not_offered_as_separate_pages() -> None:
    """Regression from a live one-page Spenglerei site.

    German trades often ship a single page whose menu is `/#leistungen`,
    `/#kontakt`. With the fragment stripped, every entry resolves back to the
    homepage the crawler is already holding — it would spend its whole page
    budget re-fetching it and paste the same text in three times.
    """
    links = discover_target_links(load("anchor_nav_onepager.html"), BASE_URL).by_role

    assert "leistungen" not in links
    assert "ueber_uns" not in links
    assert "kontakt" not in links
    # A real, separate page is still found.
    assert links["impressum"] == "https://www.example.de/impressum/"


@pytest.mark.parametrize("base,href", [
    ("https://www.example.de/", "/"),
    ("https://www.example.de/", "https://www.example.de/"),
    ("https://www.example.de/", "https://example.de/"),
    ("https://www.example.de", "/"),
    ("https://www.example.de/de/", "/de/"),
])
def test_self_links_are_rejected_however_they_are_written(base: str, href: str) -> None:
    html = f'<html><body><a href="{href}">Impressum</a></body></html>'

    assert discover_target_links(html, base).by_role == {}


def test_a_different_path_on_the_same_host_is_still_followed() -> None:
    html = '<html><body><a href="/de/impressum">Impressum</a></body></html>'

    links = discover_target_links(html, "https://www.example.de/de/").by_role

    assert links["impressum"] == "https://www.example.de/de/impressum"


def test_valueless_href_does_not_crash_the_call() -> None:
    """Regression from a live crawl: `<a href>` with no value at all.

    selectolax stores a valueless attribute as a present key holding None, so
    `attributes.get("href", "")` returns None rather than the default and the
    whole call died on `.strip()`.
    """
    html = '<html><body><a href>Menü</a><a href="/impressum">Impressum</a></body></html>'

    links = discover_target_links(html, BASE_URL).by_role

    assert links["impressum"] == "https://www.example.de/impressum"


@pytest.mark.parametrize("path", [
    "/login/", "/anmelden/", "/warenkorb/", "/checkout/", "/suche/",
    "/wp-login.php", "/mein-konto/", "/passwort-vergessen/",
])
def test_site_machinery_is_never_a_target_page(path: str) -> None:
    """A joinery's "Leistungen" link resolved to /login/ on a live site.

    Its text would then have been pasted into that company's services section.
    """
    html = f'<html><body><a href="{path}">Leistungen</a></body></html>'

    assert discover_target_links(html, BASE_URL).by_role == {}


@pytest.mark.parametrize("path", ["/leistungen/", "/sparkasse-finanzierung/"])
def test_matching_is_by_token_so_german_compounds_survive(path: str) -> None:
    """`/sparkasse/` contains "kasse" but is not a checkout page."""
    html = f'<html><body><a href="{path}">Leistungen</a></body></html>'

    assert discover_target_links(html, BASE_URL).by_role != {}


def test_structural_links_outrank_body_links_of_equal_strength() -> None:
    html = (
        "<html><body>"
        '<p><a href="/rechtliches/">Rechtliches</a></p>'
        '<footer><a href="/legal/">Legal</a></footer>'
        "</body></html>"
    )

    links = discover_target_links(html, BASE_URL).by_role

    assert links["impressum"] == "https://www.example.de/legal/"


def test_broken_markup_yields_no_links() -> None:
    assert discover_target_links("<a href=", BASE_URL).by_role == {}


# ---------------------------------------------------------------------------
# extract_js_links
# ---------------------------------------------------------------------------

def test_extracts_divi_array_and_window_open() -> None:
    urls = extract_js_links(load("divi_js_nav.html"))

    assert urls == ["/pflegeleistungen/", "/impressum/", "/kontakt/"]


def test_js_extraction_survives_malformed_divi_json() -> None:
    html = '<script>var et_link_options_data = [{"url": broken,}];</script>'

    assert extract_js_links(html) == []


def test_js_extraction_deduplicates() -> None:
    html = (
        '<script>window.open("/kontakt/"); window.open("/kontakt/");</script>'
    )

    assert extract_js_links(html) == ["/kontakt/"]


# ---------------------------------------------------------------------------
# TargetLinks
# ---------------------------------------------------------------------------

def test_ordered_follows_role_priority_and_respects_the_budget() -> None:
    links = TargetLinks()
    links.offer("kontakt", "https://x.de/kontakt")
    links.offer("impressum", "https://x.de/impressum")
    links.offer("leistungen", "https://x.de/leistungen")

    assert links.ordered(2) == ("https://x.de/impressum", "https://x.de/leistungen")


def test_ordered_deduplicates_roles_sharing_one_page() -> None:
    """Small sites put Impressum and Kontakt on the same page; fetch it once."""
    links = TargetLinks()
    links.offer("impressum", "https://x.de/kontakt")
    links.offer("kontakt", "https://x.de/kontakt")

    assert links.ordered(4) == ("https://x.de/kontakt",)


def test_offer_keeps_the_first_candidate_for_a_role() -> None:
    links = TargetLinks()
    links.offer("impressum", "https://x.de/first")
    links.offer("impressum", "https://x.de/second")

    assert links.by_role["impressum"] == "https://x.de/first"
