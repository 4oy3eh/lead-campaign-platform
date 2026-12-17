#!/usr/bin/env python3
"""Unit tests for the crawl funnel.

Offline: the network layer is replaced with a page table, so every test states
exactly which pages exist and what they contain. What is under test is the
orchestration — when work is skipped, when the budget stops, when a browser is
worth asking for, and that nothing ever raises.
"""
from __future__ import annotations

import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from enrichment.site_extractor import crawler as crawler_module  # noqa: E402
from enrichment.site_extractor.crawler import crawl  # noqa: E402
from enrichment.site_extractor.models import (  # noqa: E402
    STATUS_DEAD,
    STATUS_JUNK,
    STATUS_OK,
    ExtractConfig,
    PageFetch,
)
from shared.http_fetcher import FetchFailure  # noqa: E402

PROSE = (
    "Die Brandts Elektrotechnik GmbH plant und installiert seit 1982 "
    "elektrotechnische Anlagen für Gewerbebetriebe und private Bauherren im "
    "Ruhrgebiet. Schwerpunkte sind Photovoltaikanlagen, Ladeinfrastruktur für "
    "Elektrofahrzeuge und die Automatisierung von Gebäudetechnik nach KNX. "
    "Wir beschäftigen 24 Mitarbeiterinnen und Mitarbeiter, darunter vier "
    "Elektromeister, und übernehmen Prüfungen nach DGUV Vorschrift 3."
)


def page(body: str, links: str = "", title: str = "Brandts Elektrotechnik GmbH") -> str:
    """Build a minimal HTML page.

    Args:
        body: Paragraph text.
        links: Extra markup inserted into a nav block.
        title: Page title.

    Returns:
        HTML source.
    """
    return (
        f"<html><head><title>{title}</title></head>"
        f"<body><nav>{links}</nav><main><h1>{title}</h1><p>{body}</p></main></body></html>"
    )


HOME_LINKS = (
    '<a href="/impressum/">Impressum</a>'
    '<a href="/leistungen/">Leistungen</a>'
    '<a href="/ueber-uns/">Über uns</a>'
    '<a href="/kontakt/">Kontakt</a>'
)


@pytest.fixture
def site(monkeypatch):
    """Install a fake network and return the page table backing it.

    The table maps URL to either HTML or a FetchFailure. Fetches are recorded
    in ``site.fetched`` so tests can assert what work was skipped.
    """
    class Site(dict):
        fetched: list[str]
        rendered: list[str]
        render_html: dict[str, str]

    table = Site()
    table.fetched = []
    table.rendered = []
    table.render_html = {}

    def fake_fetch(url, config=None):
        table.fetched.append(url)
        value = table.get(url)
        if value is None:
            return FetchFailure(kind="http", http_status=404, detail=url)
        if isinstance(value, FetchFailure):
            return value
        return PageFetch(url=url, final_url=url, html=value, method="http")

    def fake_render(url, config=None):
        # The real render_page owns the feature-flag check, so the fake has to
        # honour it too or the flag test would pass against a fiction.
        if config is not None and not config.use_playwright:
            return None
        table.rendered.append(url)
        html = table.render_html.get(url)
        if html is None:
            return None
        return PageFetch(url=url, final_url=url, html=html, method="playwright")

    monkeypatch.setattr(crawler_module, "fetch_page", fake_fetch)
    monkeypatch.setattr(crawler_module, "render_page", fake_render)
    return table


# ---------------------------------------------------------------------------
# The unreachable case
# ---------------------------------------------------------------------------

def test_an_unreachable_site_is_recorded_as_dead(site) -> None:
    """A dead site is a fact worth caching, not an error to raise."""
    doc = crawl("https://x.de/")

    assert doc.status == STATUS_DEAD
    assert doc.website == "https://x.de/"
    assert doc.assembled_text == ""
    assert doc.content_hash


def test_the_failure_reason_survives_for_the_next_run(site) -> None:
    """A DNS failure and a WAF block deserve different retry decisions."""
    site["https://x.de/"] = FetchFailure(kind="blocked", http_status=403, detail="waf")

    assert crawl("https://x.de/").fetch_method == "http:blocked"


def test_nothing_is_fetched_after_the_homepage_fails(site) -> None:
    crawl("https://x.de/")

    assert site.fetched == ["https://x.de/"]


# ---------------------------------------------------------------------------
# The happy path
# ---------------------------------------------------------------------------

def test_a_full_site_yields_a_document_with_every_section(site) -> None:
    site["https://x.de/"] = page(PROSE, HOME_LINKS)
    site["https://x.de/impressum/"] = page("Brandts GmbH, HRB 12345 Musterstadt.")
    site["https://x.de/leistungen/"] = page("Photovoltaik, Wallboxen, KNX-Technik.")
    site["https://x.de/ueber-uns/"] = page("Meisterbetrieb seit 1982 in Musterstadt.")

    doc = crawl("https://x.de/")

    assert doc.status == STATUS_OK
    assert doc.impressum and doc.leistungen and doc.ueber_uns
    assert doc.pages_used[0] == "https://x.de/"
    assert len(doc.pages_used) == 4


def test_the_stored_website_stays_the_key_through_redirects(site, monkeypatch) -> None:
    """The document is keyed by what the database holds, not where it landed."""
    def redirecting_fetch(url, config=None):
        return PageFetch(url=url, final_url="https://neue-marke.de/",
                         html=page(PROSE), method="http")

    monkeypatch.setattr(crawler_module, "fetch_page", redirecting_fetch)

    doc = crawl("alte-marke.de")

    assert doc.website == "alte-marke.de"
    assert doc.final_url == "https://neue-marke.de/"


def test_a_missing_impressum_does_not_fail_the_company(site) -> None:
    site["https://x.de/"] = page(PROSE, HOME_LINKS)
    site["https://x.de/leistungen/"] = page("Photovoltaik und Wallboxen.")

    doc = crawl("https://x.de/")

    assert doc.status == STATUS_OK
    assert doc.impressum == ""
    assert doc.leistungen


def test_an_empty_target_page_contributes_nothing(site) -> None:
    site["https://x.de/"] = page(PROSE, HOME_LINKS)
    site["https://x.de/impressum/"] = "<html><body></body></html>"

    doc = crawl("https://x.de/")

    assert doc.impressum == ""
    assert doc.pages_used == ("https://x.de/",)


# ---------------------------------------------------------------------------
# The page budget
# ---------------------------------------------------------------------------

def test_the_budget_caps_the_number_of_target_pages(site) -> None:
    site["https://x.de/"] = page(PROSE, HOME_LINKS)
    for path in ("impressum", "leistungen", "ueber-uns", "kontakt"):
        site[f"https://x.de/{path}/"] = page(f"Inhalt der Seite {path} mit Text.")

    doc = crawl("https://x.de/", ExtractConfig(max_target_pages=2))

    assert len(doc.pages_used) == 3  # homepage plus two targets


def test_the_budget_is_spent_in_role_priority_order(site) -> None:
    """Impressum and services matter more than a contact form."""
    site["https://x.de/"] = page(PROSE, HOME_LINKS)
    for path in ("impressum", "leistungen", "ueber-uns", "kontakt"):
        site[f"https://x.de/{path}/"] = page(f"Inhalt der Seite {path} mit Text.")

    crawl("https://x.de/", ExtractConfig(max_target_pages=2))

    assert site.fetched[1:] == ["https://x.de/impressum/", "https://x.de/leistungen/"]


def test_a_page_shared_by_two_roles_is_fetched_once(site) -> None:
    """Small sites put Impressum and Kontakt on the same page."""
    site["https://x.de/"] = page(
        PROSE,
        '<a href="/rechtliches/">Impressum</a><a href="/rechtliches/">Kontakt</a>',
    )
    site["https://x.de/rechtliches/"] = page("Brandts GmbH, HRB 12345 Musterstadt.")

    crawl("https://x.de/")

    assert site.fetched.count("https://x.de/rechtliches/") == 1


# ---------------------------------------------------------------------------
# Escalating to a browser
# ---------------------------------------------------------------------------

def test_a_healthy_page_is_never_rendered(site) -> None:
    """A render costs 5-10x an HTTP fetch; it must stay the exception."""
    site["https://x.de/"] = page(PROSE, HOME_LINKS)

    crawl("https://x.de/", ExtractConfig(use_playwright=True))

    assert site.rendered == []


def test_a_short_but_real_page_is_left_alone(site) -> None:
    """Calibrated on live data: real pages start at 21 words, shells end at 10.

    Sharing one threshold with the document verdict escalated 2 of 26 live
    sites that were simply short, at 5-10x the cost of an HTTP fetch each.
    """
    site["https://x.de/"] = page(
        "Maler- und Lackierarbeiten in Musterstadt. Wir arbeiten fuer Privatkunden "
        "und Hausverwaltungen im gesamten Alb-Donau-Kreis seit 1994."
    )
    site.render_html["https://x.de/"] = page(PROSE)

    crawl("https://x.de/", ExtractConfig(use_playwright=True))

    assert site.rendered == []


def test_a_thin_page_is_escalated(site) -> None:
    site["https://x.de/"] = page("Kurz.")
    site.render_html["https://x.de/"] = page(PROSE)

    doc = crawl("https://x.de/", ExtractConfig(use_playwright=True))

    assert site.rendered == ["https://x.de/"]
    assert doc.fetch_method == "playwright"
    assert "Photovoltaikanlagen" in doc.home


def test_a_long_page_of_placeholders_is_escalated(site) -> None:
    """Word count alone would pass this: it is 200 words of `{{ }}` markup.

    Taken from a live Verbandsgemeinde whose headings were literally
    "{{ item.name }}".
    """
    markup = " ".join(["{{ item.name }} {{ item.kommuneName }} Ortsgemeinde"] * 40)
    site["https://x.de/"] = page(markup)
    site.render_html["https://x.de/"] = page(PROSE)

    doc = crawl("https://x.de/", ExtractConfig(use_playwright=True))

    assert site.rendered == ["https://x.de/"]
    assert doc.status == STATUS_OK


def test_a_shorter_render_still_wins_when_it_clears_a_junk_verdict(site) -> None:
    """The normal case, not an exception.

    A page of unrendered placeholders repeated down the document is far
    wordier than the handful of real sentences that replace it, so
    comparing lengths alone discarded every render that fixed something.
    """
    markup = " ".join(["{{ item.name }} {{ item.kommuneName }} Ortsgemeinde"] * 40)
    site["https://x.de/"] = page(markup)
    site.render_html["https://x.de/"] = page("Bürgermeisterwahl 2026 in der Ortsgemeinde.")

    doc = crawl("https://x.de/", ExtractConfig(use_playwright=True))

    assert doc.fetch_method == "playwright"
    assert "{{" not in doc.assembled_text


def test_a_render_that_gains_nothing_is_discarded(site) -> None:
    """Keeping the HTTP page also keeps fetch_method honest."""
    site["https://x.de/"] = page("Kurz.")
    site.render_html["https://x.de/"] = page("Kurz.")

    doc = crawl("https://x.de/", ExtractConfig(use_playwright=True))

    assert site.rendered == ["https://x.de/"]
    assert doc.fetch_method == "http"


def test_an_unavailable_browser_leaves_the_http_result(site) -> None:
    site["https://x.de/"] = page("Kurz.")

    doc = crawl("https://x.de/", ExtractConfig(use_playwright=True))

    assert doc.fetch_method == "http"
    assert doc.status != STATUS_DEAD


def test_the_flag_off_means_no_render_is_even_attempted(site) -> None:
    site["https://x.de/"] = page("Kurz.")
    site.render_html["https://x.de/"] = page(PROSE)

    doc = crawl("https://x.de/", ExtractConfig(use_playwright=False))

    assert doc.fetch_method == "http"


def test_links_are_discovered_on_the_rendered_page(site) -> None:
    """A JS site's navigation only exists after rendering."""
    site["https://x.de/"] = page("Kurz.")
    site.render_html["https://x.de/"] = page(PROSE, HOME_LINKS)
    site["https://x.de/impressum/"] = page("Brandts GmbH, HRB 12345 Musterstadt.")

    doc = crawl("https://x.de/", ExtractConfig(use_playwright=True))

    assert doc.impressum


# ---------------------------------------------------------------------------
# Junk still gets stored
# ---------------------------------------------------------------------------

def test_a_junk_site_is_returned_rather_than_dropped(site) -> None:
    """The verdict is worth caching; the next run must not re-crawl it."""
    site["https://x.de/"] = page(
        " ".join(["A PHP Error was encountered Severity 8192 deprecated"] * 40)
    )

    doc = crawl("https://x.de/")

    assert doc.status == STATUS_JUNK
    assert doc.content_hash
