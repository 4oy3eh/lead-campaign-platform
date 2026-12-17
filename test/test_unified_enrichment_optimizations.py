#!/usr/bin/env python3
"""Unit tests for token/speed optimisations in UnifiedEnrichmentWorker.

Covers the pure (no network, no Qt event loop) helpers:
  - _condense_impressum_text  — anchor-window condensing
  - _extract_homepage_essentials — lean mode and link filtering
  - _parse_json — plain JSON (structured output) and fenced fallback
  - _RedirectCache — thread-safe lookup/store and domain normalisation

Run:
    python -m pytest test/test_unified_enrichment_optimizations.py -v
"""

import os
import sys
import threading

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from enrichment.page_distill import (  # noqa: E402
    condense_impressum_text,
    extract_homepage_essentials,
)
from enrichment.redirect_cache import RedirectCache as _RedirectCache  # noqa: E402
from enrichment.result_mapping import (  # noqa: E402
    normalize_country_code,
    parse_json,
)


# ─── _condense_impressum_text ─────────────────────────────────────────────────


def test_condense_short_text_passthrough():
    text = "Geschäftsführer: Thomas Müller, info@firma.de"
    assert condense_impressum_text(text) == text


def test_condense_long_text_keeps_anchored_data():
    filler = "Lorem ipsum dolor sit amet. " * 400  # ~11 000 chars of noise
    text = (
        filler
        + " Geschäftsführer: Thomas Müller "
        + filler
        + " E-Mail: info(at)firma(punkt)de "
        + filler
        + " Hauptstraße 15, 10115 Berlin "
        + filler
    )
    condensed = condense_impressum_text(text)
    assert "Thomas Müller" in condensed
    assert "info(at)firma(punkt)de" in condensed
    assert "10115 Berlin" in condensed
    assert len(condensed) < len(text)


def test_condense_no_anchors_falls_back_to_truncation():
    text = "x" * 20_000
    condensed = condense_impressum_text(text)
    assert condensed == text[:10_000]


def test_condense_merges_overlapping_windows():
    # Two anchors 100 chars apart must yield one contiguous window, not two
    # fragments separated by the ellipsis marker.
    text = "y" * 5_000 + "Geschäftsführer: Anna Weber " + "z" * 100 + " E-Mail: a@b.de " + "y" * 5_000
    condensed = condense_impressum_text(text)
    middle = condensed.split("[…]")
    joined = [part for part in middle if "Anna Weber" in part]
    assert len(joined) == 1
    assert "a@b.de" in joined[0]


# ─── _extract_homepage_essentials ─────────────────────────────────────────────

_HTML = """
<html><head>
  <title>Goldener Hirsch — Restaurant in München</title>
  <meta name="description" content="Bayerische Küche im Herzen Münchens">
</head><body>
  <header class="site-header" id="top">
    <nav class="main-nav">
      <a href="/speisekarte" class="menu-item menu-item-42">Speisekarte</a>
      <a href="/kontakt" class="menu-item">Kontakt</a>
    </nav>
  </header>
  <h1 class="hero-title">Willkommen im Goldenen Hirschen</h1>
  <p>Traditionelle bayerische Küche seit 1897.</p>
  <a href="/produkt/schnitzel-gutschein">Gutschein kaufen</a>
  <a href="/blog/oktoberfest-2026">Blog: Oktoberfest</a>
  <a href="/impressum">Impressum</a>
  <footer class="site-footer">
    <a href="/datenschutz">Datenschutz</a>
  </footer>
</body></html>
"""


def test_essentials_full_mode_keeps_candidate_links_drops_noise():
    out = extract_homepage_essentials(_HTML, include_links=True)
    assert 'href="/impressum"' in out
    assert 'href="/kontakt"' in out
    assert 'href="/datenschutz"' in out
    # Product/blog body links are token noise — must be filtered out
    assert "schnitzel-gutschein" not in out
    assert "oktoberfest" not in out


def test_essentials_full_mode_strips_presentation_attrs():
    out = extract_homepage_essentials(_HTML, include_links=True)
    assert "menu-item-42" not in out
    assert 'class="hero-title"' not in out


def test_essentials_lean_mode_has_no_links_but_keeps_industry_signals():
    out = extract_homepage_essentials(_HTML, include_links=False)
    assert "all-links" not in out
    assert "href=" not in out
    assert "Goldener Hirsch" in out          # title
    assert "Bayerische Küche" in out          # meta description
    assert "Willkommen im Goldenen Hirschen" in out  # h1
    assert "seit 1897" in out                 # body text


def test_essentials_lean_mode_is_smaller():
    full = extract_homepage_essentials(_HTML, include_links=True)
    lean = extract_homepage_essentials(_HTML, include_links=False)
    assert len(lean) < len(full)


# ─── _parse_json ──────────────────────────────────────────────────────────────


def _parse(text):
    return parse_json(text)


def test_parse_json_plain_structured_output():
    assert _parse('{"found": true, "email": "a@b.de"}') == {
        "found": True,
        "email": "a@b.de",
    }


def test_parse_json_fenced_fallback_still_works():
    assert _parse('```json\n{"found": false}\n```') == {"found": False}


def test_parse_json_garbage_returns_none():
    assert _parse("not json at all") is None


# ─── _RedirectCache ───────────────────────────────────────────────────────────


def test_redirect_cache_normalises_www_and_scheme():
    cache = _RedirectCache()
    cache.store("https://www.firma.de/", {"email": "a@b.de"})
    assert cache.lookup("http://firma.de/home") == {"email": "a@b.de"}


def test_redirect_cache_cross_domain_detection():
    cache = _RedirectCache()
    assert cache.is_cross_domain_redirect("old-brand.de", "https://new-brand.de/")
    assert not cache.is_cross_domain_redirect("firma.de", "https://www.firma.de/start")


def test_redirect_cache_concurrent_store_lookup():
    cache = _RedirectCache()
    errors = []

    def writer(i):
        try:
            for n in range(200):
                cache.store(f"https://site-{i}-{n}.de", {"n": n})
                cache.lookup(f"https://site-{i}-{n}.de")
        except Exception as exc:  # pragma: no cover
            errors.append(exc)

    threads = [threading.Thread(target=writer, args=(i,)) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors
    assert cache.lookup("https://site-0-0.de") == {"n": 0}


# ─── _RedirectCache claim/release (parallel dedup race) ───────────────────────


def test_lookup_or_claim_returns_cached_result():
    cache = _RedirectCache()
    cache.store("https://firma.de", {"email": "a@b.de"})
    result, owns = cache.lookup_or_claim("https://www.firma.de/")
    assert result == {"email": "a@b.de"}
    assert owns is False


def test_lookup_or_claim_first_caller_owns():
    cache = _RedirectCache()
    result, owns = cache.lookup_or_claim("https://firma.de")
    assert result is None
    assert owns is True


def test_lookup_or_claim_waiter_gets_owners_result():
    cache = _RedirectCache()
    _, owns = cache.lookup_or_claim("https://firma.de")
    assert owns
    received = {}

    def waiter():
        result, owns2 = cache.lookup_or_claim("https://www.firma.de/page")
        received["result"] = result
        received["owns"] = owns2

    t = threading.Thread(target=waiter)
    t.start()
    cache.store("https://firma.de", {"email": "x@y.de"})
    t.join(timeout=5)
    assert not t.is_alive()
    assert received["result"] == {"email": "x@y.de"}
    assert received["owns"] is False


def test_lookup_or_claim_release_lets_waiter_claim():
    cache = _RedirectCache()
    _, owns = cache.lookup_or_claim("https://firma.de")
    assert owns
    received = {}

    def waiter():
        result, owns2 = cache.lookup_or_claim("https://firma.de")
        received["result"] = result
        received["owns"] = owns2

    t = threading.Thread(target=waiter)
    t.start()
    cache.release("https://firma.de")  # owner failed — no result stored
    t.join(timeout=5)
    assert not t.is_alive()
    assert received["result"] is None
    assert received["owns"] is True  # waiter takes over the analysis


def test_lookup_or_claim_abort_while_waiting():
    cache = _RedirectCache()
    cache.lookup_or_claim("https://firma.de")  # owner never finishes
    result, owns = cache.lookup_or_claim(
        "https://firma.de", should_abort=lambda: True
    )
    assert result is None
    assert owns is False


def test_register_if_absent_is_atomic_check_and_set():
    cache = _RedirectCache()
    assert cache.register_if_absent("https://firma.de", {"website": "a.de"}) is None
    existing = cache.register_if_absent("https://www.firma.de/", {"website": "b.de"})
    assert existing == {"website": "a.de"}


# ─── normalize_country_code ───────────────────────────────────────────────────


def test_country_iso_codes_pass_through():
    assert normalize_country_code("de") == "DE"
    assert normalize_country_code(" AT ") == "AT"


def test_country_names_map_to_iso():
    assert normalize_country_code("Deutschland") == "DE"
    assert normalize_country_code("Germany") == "DE"
    assert normalize_country_code("Österreich") == "AT"
    assert normalize_country_code("Schweiz") == "CH"


def test_country_unknown_returns_empty():
    # upper()[:2] would have produced garbage like "GE" — must be "" instead
    assert normalize_country_code("Atlantis") == ""
    assert normalize_country_code("") == ""
    assert normalize_country_code(None) == ""
