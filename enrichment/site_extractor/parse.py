#!/usr/bin/env python3
"""Cheap structural parsing of a single page, built on selectolax.

Pure functions over decoded HTML — no network, no database, no Qt — so the
whole module is unit-testable against saved fixtures. selectolax (lexbor) is
used rather than BeautifulSoup because this runs on every page of every site
in a 1.2M-row database, where parser cost is the budget.

Two jobs:
  * :func:`parse_structure` — title, meta description, JSON-LD types, H1-H3
    and body text, i.e. everything needed to judge a page before spending
    main-text extraction on it.
  * :func:`discover_target_links` — deterministic, AI-free discovery of the
    internal pages worth following (Impressum, Leistungen, Über uns, Kontakt).

Both take already-decoded ``str``: decoding belongs to the fetcher
(:mod:`shared.http_fetcher`), which resolves the charset once and correctly.
"""
from __future__ import annotations

import json
import logging
import re
from urllib.parse import urljoin, urlsplit

from selectolax.lexbor import LexborHTMLParser

from enrichment.site_extractor.models import PageStructure, TargetLinks

logger = logging.getLogger(__name__)

# Tags carrying no readable content. Dropped before any text is taken.
_NOISE_TAGS = ("script", "style", "noscript", "template", "svg", "iframe")

# Keywords per link role, in the order they are tried. German first: these are
# German SMB sites, and an English label on such a site is the exception.
_ROLE_KEYWORDS: dict[str, tuple[str, ...]] = {
    "impressum": (
        "impressum", "imprint", "legal-notice", "legalnotice",
        "anbieterkennzeichnung", "pflichtangaben", "rechtliches", "legal",
    ),
    "leistungen": (
        "leistungen", "dienstleistungen", "produkte", "angebot", "portfolio",
        "loesungen", "lösungen", "services", "service",
    ),
    "ueber_uns": (
        "ueber-uns", "ueber_uns", "über-uns", "ueberuns", "about-us", "about",
        "unternehmen", "wir-ueber-uns", "philosophie", "firma",
    ),
    "kontakt": ("kontakt", "contact", "ansprechpartner", "anfrage"),
}

# Schemes and pseudo-links that never lead to a readable page.
_DEAD_SCHEMES = ("mailto:", "tel:", "javascript:", "data:", "#")

# Words that make a path site machinery rather than a description of the
# business. Observed in a live sample: a company's "Leistungen" link scored on
# its anchor text alone and resolved to /login/, whose text would then have
# been pasted into the services section of that company's document.
#
# Matched against whole tokens of a path segment, not as substrings: German
# compounds make substring matching wrong in both directions — `/mein-konto/`
# has to be caught although "konto" is not at a slash, while `/sparkasse/`
# must survive although it contains "kasse".
_MACHINERY_TOKENS = frozenset({
    "login", "logout", "signin", "anmelden", "abmelden", "registrieren",
    "registrierung", "passwort", "password", "konto", "account",
    "warenkorb", "cart", "checkout", "kasse", "bestellung",
    "suche", "search", "sitemap", "feed", "rss", "admin", "cookies",
})
_TOKEN_SPLIT_RE = re.compile(r"[-_.]+")

# Divi and similar page builders hide navigation behind JS. These two patterns
# are ported from the production heuristics in enrichment/page_distill.py,
# where they are what makes builder-based sites resolvable at all.
_DIVI_LINKS_RE = re.compile(r"var\s+et_link_options_data\s*=\s*(\[[\s\S]*?\])\s*;")
_WINDOW_OPEN_RE = re.compile(r'window\.open\s*\(\s*["\']([^"\'#][^"\']*)["\']')


def parse_structure(html: str) -> PageStructure:
    """Extract the cheap structural signals from one page.

    Args:
        html: Decoded page source.

    Returns:
        A :class:`PageStructure`. Never raises: unparseable markup yields an
        empty structure, because one broken page must not abort a crawl.
    """
    try:
        tree = LexborHTMLParser(html)
    except Exception as exc:  # noqa: BLE001 — lexbor raises bare exceptions
        logger.warning(f"selectolax could not parse a {len(html)}-char page: {exc}")
        return PageStructure()

    title_node = tree.css_first("title")
    title = _flatten(title_node.text()) if title_node else ""
    meta = _meta_description(tree)

    jsonld = _jsonld_types(tree)
    headings = tuple(
        text for node in tree.css("h1, h2, h3")
        if (text := _flatten(node.text()))
    )

    # Strip noise only now: JSON-LD lives in a <script>, so it has to be read
    # before the script tags are removed.
    tree.strip_tags(list(_NOISE_TAGS))
    body = tree.body
    body_text = " ".join(body.text(separator=" ", strip=True).split()) if body else ""

    return PageStructure(
        title=title,
        meta_description=meta,
        jsonld_types=jsonld,
        headings=headings,
        body_text=body_text,
    )


def _flatten(text: str) -> str:
    """Collapse all whitespace in *text* to single spaces and strip it.

    Title, meta description and headings are pretty-printed across several
    source lines often enough that leaving their newlines in matters: these
    fields are written into the assembled document as one ``FIELD: value``
    line each, so an embedded newline breaks that format, and the runs of
    indentation are tokens paid for with nothing.

    Args:
        text: Raw node text or attribute value.

    Returns:
        Single-line text with normalised spacing.
    """
    return " ".join(text.split())


def _meta_description(tree: LexborHTMLParser) -> str:
    """Return the page description, preferring the standard meta tag.

    Every ``<meta>`` is walked and its attribute names lowercased rather than
    relying on a ``meta[name="description"]`` selector: attribute names are
    case-insensitive in HTML, and older hand-written German SMB pages really
    do ship ``<meta Name="Description">``, which an exact selector misses.

    Args:
        tree: Parsed document.

    Returns:
        Flattened description text, or "" when the page declares none.
    """
    og_fallback = ""
    for node in tree.css("meta"):
        attrs = {k.lower(): (v or "") for k, v in node.attributes.items()}
        content = attrs.get("content", "")
        if not content:
            continue
        if attrs.get("name", "").lower() == "description":
            return _flatten(content)
        if not og_fallback and attrs.get("property", "").lower() == "og:description":
            og_fallback = _flatten(content)
    return og_fallback


def _jsonld_types(tree: LexborHTMLParser) -> tuple[str, ...]:
    """Collect schema.org ``@type`` values from every JSON-LD block.

    Scripts are matched on a lowercased ``type`` attribute *containing*
    ``ld+json`` rather than equalling ``application/ld+json``: several CMSes
    append a charset, and an exact selector silently finds nothing on them.

    Args:
        tree: Parsed document.

    Returns:
        Deduplicated types in document order. Malformed JSON-LD — common on
        sites whose plugin injects a trailing comma — is skipped silently
        rather than failing the page.
    """
    found: list[str] = []
    for node in tree.css("script"):
        script_type = (node.attributes.get("type") or "").lower()
        if "ld+json" not in script_type:
            continue
        try:
            data = json.loads(node.text())
        except (ValueError, TypeError):
            continue
        _collect_types(data, found)
    return tuple(dict.fromkeys(found))


def _collect_types(node: object, found: list[str], depth: int = 0) -> None:
    """Append every ``@type`` reachable through lists and ``@graph`` to *found*.

    Yoast — the dominant SEO plugin on the WordPress sites that make up much of
    this corpus — does not put entities at the top level. It emits a single
    object whose ``@graph`` holds the Organization, WebSite and LocalBusiness
    nodes, so reading only the top-level ``@type`` returns nothing at all on
    those pages.

    Descent is deliberately limited to lists and ``@graph``. Following every
    nested property instead would drag in the ``PostalAddress``,
    ``ImageObject`` and ``BreadcrumbList`` types of an entity's sub-objects,
    which say nothing about what the company is.

    Args:
        node: Parsed JSON-LD fragment.
        found: Accumulator, mutated in place.
        depth: Current recursion depth; guards against pathological nesting.
    """
    if depth > 4:
        return
    if isinstance(node, list):
        for item in node:
            _collect_types(item, found, depth + 1)
        return
    if not isinstance(node, dict):
        return
    raw = node.get("@type")
    values = raw if isinstance(raw, list) else [raw]
    found.extend(str(v) for v in values if isinstance(v, str))
    if "@graph" in node:
        _collect_types(node["@graph"], found, depth + 1)


def discover_target_links(html: str, base_url: str) -> TargetLinks:
    """Find the internal pages worth fetching, without asking a model.

    Every anchor is scored per role and the best candidate wins, so a real
    ``/leistungen/`` beats a blog post at ``/blog/unsere-leistungen-2019``:

      * 3 — a path segment *is* the keyword (``/impressum``, ``/de/impressum/``)
      * 2 — a path segment *contains* it (``/unsere-leistungen-2019``)
      * 1 — only the visible link text matches (``Rechtliches``)

    plus 1 when the anchor sits in a ``header``/``nav``/``footer``, where a
    site's real navigation lives. Ties keep the first match in document order.

    Args:
        html: Decoded page source.
        base_url: URL the page was served from; relative hrefs resolve
            against it and off-site links are rejected against its host.

    Returns:
        A :class:`TargetLinks` holding at most one absolute URL per role.
    """
    try:
        tree = LexborHTMLParser(html)
    except Exception as exc:  # noqa: BLE001 — lexbor raises bare exceptions
        logger.warning(f"selectolax could not parse links from {base_url}: {exc}")
        return TargetLinks()

    # ``attributes.get(name, default)`` cannot be trusted here: selectolax
    # stores a valueless attribute as a present key whose value is None, so a
    # bare ``<a href>`` — which real pages do contain — returns None rather
    # than the default and crashed the whole call on .strip().
    structural = {
        (node.attributes.get("href") or "").strip()
        for node in tree.css("header a[href], nav a[href], footer a[href]")
    }

    candidates: list[tuple[str, str, bool]] = [
        (href, node.text(strip=True), href in structural)
        for node in tree.css("a[href]")
        if (href := (node.attributes.get("href") or "").strip())
    ]
    # JS-only navigation carries no anchor text and no structural context.
    candidates.extend((href, "", False) for href in extract_js_links(html))

    return _score_candidates(candidates, base_url)


def _score_candidates(
    candidates: list[tuple[str, str, bool]],
    base_url: str,
) -> TargetLinks:
    """Pick the best URL per role from scored anchor candidates.

    Args:
        candidates: Tuples of ``(href, link_text, is_structural)``.
        base_url: URL used to resolve and host-check each href.

    Returns:
        Populated :class:`TargetLinks`.
    """
    best: dict[str, tuple[int, str]] = {}
    for href, text, is_structural in candidates:
        url = _resolve(href, base_url)
        if url is None:
            continue
        segments = [s for s in urlsplit(url).path.lower().split("/") if s]
        lowered_text = text.lower()
        for role, keywords in _ROLE_KEYWORDS.items():
            score = _role_score(segments, lowered_text, keywords)
            if not score:
                continue
            if is_structural:
                score += 1
            if score > best.get(role, (0, ""))[0]:
                best[role] = (score, url)

    links = TargetLinks()
    for role, (_score, url) in best.items():
        links.offer(role, url)
    return links


def _role_score(segments: list[str], link_text: str, keywords: tuple[str, ...]) -> int:
    """Score one link against one role's keywords.

    Args:
        segments: Lowercased path segments of the resolved URL.
        link_text: Lowercased visible anchor text.
        keywords: Keywords for the role being scored.

    Returns:
        3 for an exact path segment, 2 for a containing segment, 1 for a text
        match only, 0 for no match. The best keyword wins, not the first one
        to match: a link whose path segment *is* ``legal`` must not be scored
        as a weak text hit just because ``impressum`` is tried earlier.
    """
    best = 0
    for keyword in keywords:
        for segment in segments:
            # A trailing extension is still an exact hit: /impressum.html.
            if segment == keyword or segment.split(".")[0] == keyword:
                return 3
        if any(keyword in segment for segment in segments):
            best = max(best, 2)
        elif keyword in link_text:
            best = max(best, 1)
    return best


def _resolve(href: str, base_url: str) -> str | None:
    """Turn *href* into an absolute, same-site URL on another page, or reject it.

    Rejects dead schemes, fragment-only links, anything pointing at another
    host — a local franchise site linking to its franchisor's Impressum must
    not contaminate this company's document — and anything that resolves back
    to *base_url* itself.

    That last rule matters on one-page sites, which are common among German
    trades: their menu is ``/#leistungen``, ``/#kontakt``, and stripping the
    fragment turns every entry into the page the crawler is already holding.
    Without this check the crawler would spend its whole page budget
    re-fetching the homepage and paste it into the document three times.

    Args:
        href: Raw href attribute value.
        base_url: URL to resolve against.

    Returns:
        Absolute URL of a *different* page without its fragment, or None.
    """
    href = href.strip()
    if not href or href.lower().startswith(_DEAD_SCHEMES):
        return None
    try:
        absolute = urljoin(base_url, href)
    except ValueError:
        return None
    parts = urlsplit(absolute)
    if parts.scheme not in ("http", "https"):
        return None
    if _bare_host(parts.netloc) != _bare_host(urlsplit(base_url).netloc):
        return None
    if _is_machinery(parts.path):
        return None
    resolved = parts._replace(fragment="").geturl()
    if _same_page(resolved, base_url):
        return None
    return resolved


def _same_page(url: str, base_url: str) -> bool:
    """Report whether *url* addresses the same page as *base_url*.

    Args:
        url: Candidate URL, fragment already removed.
        base_url: The page currently being parsed.

    Returns:
        True when host, path and query match, treating an empty path as ``/``
        so ``https://x.de`` and ``https://x.de/`` are one page.
    """
    left, right = urlsplit(url), urlsplit(base_url)
    return (
        _bare_host(left.netloc) == _bare_host(right.netloc)
        and (left.path or "/") == (right.path or "/")
        and left.query == right.query
    )


def _is_machinery(path: str) -> bool:
    """Report whether *path* addresses site machinery rather than content.

    Args:
        path: URL path.

    Returns:
        True when any hyphen/underscore/dot-separated token of any path
        segment is in :data:`_MACHINERY_TOKENS`.
    """
    for segment in path.lower().split("/"):
        if not segment:
            continue
        if any(token in _MACHINERY_TOKENS for token in _TOKEN_SPLIT_RE.split(segment)):
            return True
    return False


def _bare_host(netloc: str) -> str:
    """Return *netloc* lowercased, without credentials, port, or ``www.``.

    Args:
        netloc: Network location part of a URL.

    Returns:
        Comparable host string, so ``www.example.de:443`` and ``example.de``
        count as the same site.
    """
    host = netloc.lower().rsplit("@", 1)[-1].split(":", 1)[0]
    return host[4:] if host.startswith("www.") else host


def extract_js_links(html: str) -> list[str]:
    """Recover navigation URLs that page builders hide inside JavaScript.

    Divi stores its menu in an ``et_link_options_data`` array and other
    builders call ``window.open``; on such sites the static ``<a href>`` set
    is missing exactly the Impressum link that matters. Regex over the raw
    source, deliberately: these URLs are not in the DOM to be queried.

    Args:
        html: Raw page source.

    Returns:
        Raw href strings in discovery order, deduplicated. Resolution and
        host-checking are the caller's job.
    """
    found: list[str] = []

    divi = _DIVI_LINKS_RE.search(html)
    if divi:
        try:
            entries = json.loads(divi.group(1))
        except (ValueError, TypeError):
            entries = []
        for entry in entries:
            if isinstance(entry, dict) and (url := str(entry.get("url") or "").strip()):
                found.append(url)

    found.extend(match.group(1).strip() for match in _WINDOW_OPEN_RE.finditer(html))
    return list(dict.fromkeys(url for url in found if url))
