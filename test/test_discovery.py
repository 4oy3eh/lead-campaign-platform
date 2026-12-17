#!/usr/bin/env python3
"""Unit tests for the discovery module's pure logic.

Covers everything that runs without a network, a database or Qt: domain
normalisation, the denylist, batch dedup, over-fetch sizing, slug stability and
the tolerant JSON parsers that stand between a grounded model answer and the
database.
"""
from __future__ import annotations

import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from discovery.candidate_filter import (  # noqa: E402
    STATUS_DENYLISTED,
    STATUS_SAVED,
    FilterStats,
    is_denylisted,
    load_denylist,
    normalize_domain,
    prefilter,
)
from discovery.llm_client import (  # noqa: E402
    DiscoveryLLMError,
    parse_json_array,
    parse_json_object,
    strip_fences,
)
from workers.discovery_worker import over_fetch_count, slugify  # noqa: E402


# ---------------------------------------------------------------------------
# normalize_domain
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("url,expected", [
    ("https://www.telekom.de/", "telekom.de"),
    ("http://vodafone.de", "vodafone.de"),
    ("www.o2online.de", "o2online.de"),
    ("telefonica.de", "telefonica.de"),
    ("HTTPS://WWW.Example.DE", "example.de"),
    ("https://sub.domain.example.com/path?q=1#frag", "example.com"),
    # Multi-label public suffixes must not be split naively.
    ("https://shop.example.co.uk", "example.co.uk"),
    ("https://example.com.au", "example.com.au"),
    ("https://www.example.de:8443/impressum", "example.de"),
])
def test_normalize_domain_extracts_registrable_domain(url, expected):
    assert normalize_domain(url) == expected


@pytest.mark.parametrize("url", [
    "", "   ", "not a url", "https://192.168.0.1/", "https://localhost:8080",
    None, 42,
])
def test_normalize_domain_rejects_unusable_input(url):
    assert normalize_domain(url) == ""


def test_normalize_domain_works_without_tldextract(monkeypatch):
    # Deployment (update.bat) is a plain `git reset --hard` with no pip step,
    # so a machine that has not refreshed its dependencies must still produce
    # CORRECT domains from the built-in suffix list.
    from discovery import candidate_filter as cf

    monkeypatch.setattr(cf, "_extractor", None)
    monkeypatch.setattr(cf, "_extractor_missing", True)

    assert cf.normalize_domain("https://www.telekom.de/") == "telekom.de"
    assert cf.normalize_domain("https://shop.example.co.uk") == "example.co.uk"
    assert cf.normalize_domain("https://sub.domain.example.com/x") == "example.com"
    # Never invent a domain out of a bare public suffix.
    assert cf.normalize_domain("https://co.uk") == ""
    assert cf.normalize_domain("https://192.168.0.1/") == ""
    assert cf.normalize_domain("https://localhost:8080") == ""


def test_normalize_domain_is_case_and_www_insensitive():
    variants = [
        "https://www.example.de",
        "http://example.de/",
        "EXAMPLE.DE",
        "https://WWW.Example.de/kontakt",
    ]
    assert len({normalize_domain(v) for v in variants}) == 1


# ---------------------------------------------------------------------------
# denylist
# ---------------------------------------------------------------------------

def test_denylist_loads_and_covers_the_named_portals():
    denylist = load_denylist()
    assert denylist, "denylist.json should not be empty"
    # The portals the spec calls out by name must be in there.
    for domain in ("check24.de", "verivox.de", "gelbeseiten.de", "wlw.de"):
        assert domain in denylist


def test_is_denylisted_matches_normalised_domains():
    assert is_denylisted("check24.de")
    assert not is_denylisted("telekom.de")
    assert not is_denylisted("")


def test_denylist_catches_subdomains_via_normalisation():
    # A subdomain of a portal normalises to the portal's registrable domain,
    # so it is caught without needing its own denylist entry.
    assert is_denylisted(normalize_domain("https://strom.check24.de/tarife"))


# ---------------------------------------------------------------------------
# prefilter
# ---------------------------------------------------------------------------

def test_prefilter_keeps_real_candidates():
    stats = FilterStats()
    seen: set[str] = set()
    result = prefilter(
        [
            {"name": "Telekom", "url": "https://www.telekom.de"},
            {"name": "Vodafone", "url": "https://www.vodafone.de"},
        ],
        seen,
        stats,
    )
    assert [c.domain for c in result] == ["telekom.de", "vodafone.de"]
    assert all(c.status == STATUS_SAVED for c in result)
    assert stats.duplicates == 0 and stats.denylisted == 0


def test_prefilter_dedups_by_registrable_domain():
    stats = FilterStats()
    seen: set[str] = set()
    result = prefilter(
        [
            {"name": "Example", "url": "https://www.example.de"},
            {"name": "Example GmbH", "url": "http://example.de/impressum"},
            {"name": "Example Shop", "url": "https://shop.example.de"},
        ],
        seen,
        stats,
    )
    assert len(result) == 1
    assert stats.duplicates == 2


def test_prefilter_flags_denylisted_without_dropping_the_audit_trail():
    stats = FilterStats()
    seen: set[str] = set()
    result = prefilter(
        [{"name": "Check24", "url": "https://www.check24.de"}], seen, stats
    )
    assert len(result) == 1, "rejected candidates stay for the review list"
    assert result[0].status == STATUS_DENYLISTED
    assert stats.denylisted == 1


def test_prefilter_counts_unusable_entries():
    stats = FilterStats()
    seen: set[str] = set()
    result = prefilter(
        [
            {"name": "", "url": "https://example.de"},
            {"name": "No URL", "url": ""},
            {"name": "Bad URL", "url": "not a url"},
            {},
        ],
        seen,
        stats,
    )
    assert result == []
    assert stats.unparsable == 4


def test_prefilter_respects_domains_seen_in_an_earlier_round():
    stats = FilterStats()
    seen = {"telekom.de"}
    result = prefilter(
        [{"name": "Telekom", "url": "https://www.telekom.de"}], seen, stats
    )
    assert result == []
    assert stats.duplicates == 1


def test_prefilter_records_every_domain_it_saw():
    seen: set[str] = set()
    prefilter(
        [
            {"name": "Telekom", "url": "https://www.telekom.de"},
            {"name": "Check24", "url": "https://www.check24.de"},
        ],
        seen,
        FilterStats(),
    )
    # Rejected domains are remembered too, so a top-up round cannot re-offer them.
    assert seen == {"telekom.de", "check24.de"}


# ---------------------------------------------------------------------------
# over_fetch_count
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("target", [1, 5, 10, 20, 50])
def test_over_fetch_always_asks_for_more_than_the_target(target):
    assert over_fetch_count(target) > target


def test_over_fetch_pads_small_targets_by_a_flat_amount():
    # 1.5x of 2 is 3 — too thin a buffer, so the +5 floor takes over.
    assert over_fetch_count(2) == 7


def test_over_fetch_is_capped():
    assert over_fetch_count(500) == 120


# ---------------------------------------------------------------------------
# slugify
# ---------------------------------------------------------------------------

def test_slugify_is_stable_for_the_same_query():
    query = "Mobilfunk Netzbetreiber Deutschland"
    assert slugify(query) == slugify(query)


def test_slugify_produces_a_safe_tag():
    slug = slugify("Mobilfunk Netzbetreiber Deutschland")
    assert slug == "mobilfunk-netzbetreiber-deutschland"


def test_slugify_handles_umlauts_and_punctuation():
    slug = slugify("Verpackung & Wellpappe (Bayern), Süddeutschland")
    assert slug and all(ch.isalnum() or ch == "-" for ch in slug)
    assert not slug.startswith("-") and not slug.endswith("-")


def test_slugify_truncates_on_a_word_boundary():
    slug = slugify("a" * 10 + " " + "b" * 60)
    assert len(slug) <= 40
    assert not slug.endswith("-")


def test_slugify_never_returns_empty():
    assert slugify("") == "query"
    assert slugify("!!!") == "query"
    assert slugify("日本語") == "query"


# ---------------------------------------------------------------------------
# JSON parsing
# ---------------------------------------------------------------------------

def test_strip_fences_removes_markdown_wrappers():
    assert strip_fences('```json\n[{"a": 1}]\n```') == '[{"a": 1}]'
    assert strip_fences('```\n[]\n```') == '[]'
    assert strip_fences('[]') == '[]'


def test_parse_json_array_accepts_a_clean_answer():
    result = parse_json_array('[{"name": "Telekom", "url": "https://telekom.de"}]')
    assert result == [{"name": "Telekom", "url": "https://telekom.de"}]


def test_parse_json_array_survives_fences_and_prose():
    # Grounded answers routinely carry a sentence of commentary.
    answer = (
        "Here are the suppliers I found:\n"
        '```json\n[{"name": "Vodafone", "url": "https://vodafone.de"}]\n```\n'
        "Let me know if you need more."
    )
    assert parse_json_array(answer) == [
        {"name": "Vodafone", "url": "https://vodafone.de"}
    ]


def test_parse_json_array_drops_malformed_entries_but_keeps_good_ones():
    answer = (
        '[{"name": "OK", "url": "https://ok.de"}, '
        '{"name": "", "url": "https://no-name.de"}, '
        '{"url": "https://missing-name.de"}, '
        '{"name": "No URL"}, '
        '"a bare string", '
        '42]'
    )
    assert parse_json_array(answer) == [{"name": "OK", "url": "https://ok.de"}]


def test_parse_json_array_accepts_an_empty_result():
    assert parse_json_array("[]") == []


def test_parse_json_array_accepts_key_aliases():
    # The grounded search cannot use a response schema (it would suppress the
    # web search), so nothing pins the field names: the same prompt returns
    # "name" on one call and "company_name" on the next. Observed live.
    answer = (
        '[{"company_name": "THIMM Group", "url": "https://www.thimm.de"}, '
        '{"company": "Palm", "website": "https://www.palm.de"}, '
        '{"title": "Kolb", "homepage": "https://kolb-wellpappe.com"}]'
    )
    assert parse_json_array(answer) == [
        {"name": "THIMM Group", "url": "https://www.thimm.de"},
        {"name": "Palm", "url": "https://www.palm.de"},
        {"name": "Kolb", "url": "https://kolb-wellpappe.com"},
    ]


def test_parse_json_array_key_aliases_are_case_insensitive():
    answer = '[{"Company_Name": "Example", "URL": "https://example.de"}]'
    assert parse_json_array(answer) == [
        {"name": "Example", "url": "https://example.de"}
    ]


def test_parse_json_array_prefers_the_canonical_key_over_an_alias():
    answer = (
        '[{"name": "Canonical", "company_name": "Alias", '
        '"url": "https://a.de", "website": "https://b.de"}]'
    )
    assert parse_json_array(answer) == [
        {"name": "Canonical", "url": "https://a.de"}
    ]


@pytest.mark.parametrize("answer", [
    "", "   ", "I could not find any suppliers.", "```json\n```",
    '{"name": "not an array"}', "[unclosed",
])
def test_parse_json_array_raises_on_unusable_answers(answer):
    with pytest.raises(DiscoveryLLMError):
        parse_json_array(answer)


def test_parse_json_object_reads_the_refinement_shape():
    assert parse_json_object('{"ok": true, "query": "x"}') == {"ok": True, "query": "x"}


def test_parse_json_object_raises_without_an_object():
    with pytest.raises(DiscoveryLLMError):
        parse_json_object("[]")
