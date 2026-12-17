#!/usr/bin/env python3
"""The funnel: turn a website into one compact document, spending as little as possible.

Orchestration only — every step is implemented elsewhere in this package, and
this module decides *whether* to take it. Each stage exists to stop work early:

    fetch homepage ──► unreachable?          → dead, stop
    parse + extract ─► nothing readable?     → one browser render, or empty
    discover links ──► worth following?      → at most max_target_pages fetches
    assemble ────────► junk or too thin?     → recorded as such, still stored

Knowing a site is junk is worth keeping, so a rejected document is returned
rather than thrown away: the next run reads the verdict from cache instead of
paying for the crawl again.
"""
from __future__ import annotations

import logging

from enrichment.site_extractor.assemble import (
    HEADING_JOINER,
    assemble_document,
    detect_junk,
)
from enrichment.site_extractor.content import extract_main_text
from enrichment.site_extractor.fetch import fetch_page, render_page
from enrichment.site_extractor.models import (
    STATUS_DEAD,
    CompactSiteDoc,
    ExtractConfig,
    PageFetch,
    PageStructure,
    TARGET_ROLES,
    content_hash,
)
from enrichment.site_extractor.parse import discover_target_links, parse_structure

logger = logging.getLogger(__name__)


def crawl(website: str, config: ExtractConfig | None = None) -> CompactSiteDoc:
    """Crawl one website and return its compact document.

    Never raises and never returns None: an unreachable site produces a
    document with ``status='dead'``, which is itself a fact worth caching.

    Args:
        website: The stored ``companies.website`` value. Used as the document's
            key, so it is returned unchanged however the site redirects.
        config: Caps, thresholds and the Playwright flag. Defaults when omitted.

    Returns:
        A :class:`CompactSiteDoc`.
    """
    cfg = config or ExtractConfig()

    home = fetch_page(website, cfg)
    if not isinstance(home, PageFetch):
        logger.info(f"{website}: unreachable ({home.kind}) — {home.detail}")
        return _dead_document(website, home.kind)

    home, structure, home_text = _read_homepage(home, cfg)

    links = discover_target_links(home.html, home.final_url)
    sections, target_pages = _read_target_pages(links, cfg)

    doc = assemble_document(
        website=website,
        final_url=home.final_url,
        structure=structure,
        home_text=home_text,
        sections=sections,
        pages_used=(home.final_url, *target_pages),
        fetch_method=home.method,
        config=cfg,
    )
    logger.debug(
        f"{website}: status={doc.status} score={doc.signal_score} "
        f"pages={len(doc.pages_used)} method={doc.fetch_method}"
    )
    return doc


def _read_homepage(
    home: PageFetch,
    config: ExtractConfig,
) -> tuple[PageFetch, PageStructure, str]:
    """Parse the homepage, escalating to a browser when it reads as empty.

    The gate is deliberately not word count alone. A page can carry hundreds of
    words and still be nothing but unrendered ``{{ template }}`` placeholders —
    on one live Verbandsgemeinde exactly that produced 209 words of markup —
    so a junk verdict escalates too. Escalation happens at most once, because
    a render costs 5-10× an HTTP fetch.

    Args:
        home: The homepage as fetched over HTTP.
        config: Threshold and Playwright flag.

    Returns:
        Tuple of the page finally used, its structure, and its main text.
    """
    structure = parse_structure(home.html)
    text = extract_main_text(home.html, home.final_url)

    if not _needs_rendering(structure, text, config):
        return home, structure, text

    rendered = render_page(home.final_url, config)
    if rendered is None:
        return home, structure, text

    rendered_structure = parse_structure(rendered.html)
    rendered_text = extract_main_text(rendered.html, rendered.final_url)
    if not _is_better(
        _junk_verdict(rendered_structure, rendered_text), rendered_text,
        _junk_verdict(structure, text), text,
    ):
        # A render that gained nothing is not worth carrying: keeping the HTTP
        # result also keeps fetch_method honest about where the text came from.
        logger.debug(f"{home.final_url}: render gained nothing, keeping the HTTP page")
        return home, structure, text

    logger.info(f"{home.final_url}: recovered by rendering")
    return rendered, rendered_structure, rendered_text


def _needs_rendering(
    structure: PageStructure,
    text: str,
    config: ExtractConfig,
) -> bool:
    """Report whether the homepage is worth a browser render.

    Args:
        structure: Parsed homepage.
        text: Its main text.
        config: Supplies :attr:`~ExtractConfig.render_threshold_words`.

    Returns:
        True when the page carries almost no text, or when what it does carry
        is placeholder markup or a bot wall rather than content.
    """
    if len(text.split()) < config.render_threshold_words:
        return True
    return _junk_verdict(structure, text) in ("unrendered_template", "blocked")


def _junk_verdict(structure: PageStructure, text: str) -> str:
    """Judge a page the way the escalation gate does: headings *and* text.

    Args:
        structure: Parsed page.
        text: Its main text.

    Returns:
        The reason from :func:`detect_junk`, or "".
    """
    headings = HEADING_JOINER.join(structure.headings)
    return detect_junk(f"{headings}\n{text}")


def _is_better(new_junk: str, new_text: str, old_junk: str, old_text: str) -> bool:
    """Decide whether a rendered page should replace the HTTP one.

    Clearing a junk verdict counts even when the render is *shorter*, and
    that case is the normal one rather than the exception: a page of
    unrendered placeholders repeated down the document is far wordier than
    the handful of real sentences that replace it. Comparing lengths alone
    would therefore discard every render that actually fixed something.

    Args:
        new_junk: Junk verdict for the rendered page, "" when clean.
        new_text: Main text of the rendered page.
        old_junk: Junk verdict for the HTTP page, "" when clean.
        old_text: Main text of the HTTP page.

    Returns:
        True when the render clears a junk verdict or carries more words.
    """
    if old_junk and not new_junk:
        return True
    if new_junk and not old_junk:
        return False
    return len(new_text.split()) > len(old_text.split())


def _read_target_pages(
    links,
    config: ExtractConfig,
) -> tuple[dict[str, str], tuple[str, ...]]:
    """Fetch the discovered internal pages and return their text per role.

    Roles are visited in :data:`TARGET_ROLES` priority order and the budget is
    shared, so a site with four candidates spends it on the Impressum and the
    services page rather than on whatever happened to be found first. Pages
    that fail or turn out empty simply do not contribute; one missing
    Impressum is not a reason to fail a company.

    Args:
        links: :class:`~enrichment.site_extractor.models.TargetLinks` from
            discovery.
        config: Supplies the page budget and timeout.

    Returns:
        Tuple of role-to-text mapping and the final URLs that contributed.
    """
    sections: dict[str, str] = {}
    used: list[str] = []
    seen: set[str] = set()

    for role in TARGET_ROLES:
        if len(used) >= config.max_target_pages:
            break
        url = links.by_role.get(role)
        if not url or url in seen:
            continue
        seen.add(url)

        page = fetch_page(url, config)
        if not isinstance(page, PageFetch):
            logger.debug(f"{url}: target page unreachable ({page.kind})")
            continue
        text = extract_main_text(page.html, page.final_url)
        if not text.strip():
            continue
        sections[role] = text
        used.append(page.final_url)

    return sections, tuple(used)


def _dead_document(website: str, kind: str) -> CompactSiteDoc:
    """Build the document for a site that could not be fetched at all.

    Args:
        website: The stored website value.
        kind: The fetcher's failure category, kept so a later run can tell a
            DNS failure from a WAF block without re-fetching.

    Returns:
        An empty document with ``status='dead'``.
    """
    return CompactSiteDoc(
        website=website,
        status=STATUS_DEAD,
        fetch_method=f"http:{kind}",
        content_hash=content_hash(""),
    )
