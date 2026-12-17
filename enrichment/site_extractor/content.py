#!/usr/bin/env python3
"""Main-text extraction: the readable body of a page, without the chrome.

Pure functions over decoded HTML — no network, no database, no Qt. This is the
step that answers "what does this business actually do", by throwing away
navigation, cookie banners, sidebars and footers and keeping the prose.

trafilatura does the work. Hand-written boilerplate removal is exactly what
this module replaces: `page_distill.extract_homepage_essentials` capped body
text at 3,000 characters of unseparated markup soup, which is neither dense
enough to classify on nor small enough to be cheap.
"""
from __future__ import annotations

import logging
import re

import trafilatura

from enrichment.site_extractor.parse import parse_structure

logger = logging.getLogger(__name__)

# Whitespace normalisation: leading and trailing spaces per line, and runs
# of blank lines down to one. Paragraph breaks are kept — they are structure
# an LLM reads, and they cost one byte.
#
# Leading indentation has to go for more than tidiness: templating engines
# emit the same heading twice, once indented, and the two copies are
# different strings for as long as the whitespace survives.
_EDGE_SPACE_RE = re.compile(r"^[ \t]+|[ \t]+$", re.MULTILINE)
_BLANK_RUN_RE = re.compile(r"\n{3,}")

# Accessibility jump links: markup for screen readers, never content, and
# trafilatura keeps them. A Verband homepage extracted to 38 words of which
# "Skip to main content" and "Skip to page footer" were two.
_SKIPLINK_RE = re.compile(
    r"^\s*(skip to (main|page)[\w ]*|zum inhalt springen"
    r"|direkt zum inhalt|zur (haupt)?navigation springen|zur suche springen)"
    r"\s*$",
    re.IGNORECASE | re.MULTILINE,
)


def extract_main_text(html: str, url: str = "") -> str:
    """Extract the readable main text of a page.

    Runs trafilatura in its default balance with tables kept.

    ``favor_precision`` was tried first and rejected on evidence: on live
    German SMB sites it discards most of the page. A Spenglerei running a page
    builder yielded 14 words in precision mode against 106 in the default one,
    and what those 14 words contained was a sidebar, not the business
    description. A physiotherapy practice lost 265 → 324, a pizzeria 213 → 242.
    Precision mode is tuned for article pages; this corpus is small-business
    sites whose content lives in styled ``div`` blocks and sliders, which it
    reads as boilerplate. On the clean reference fixture both modes return the
    identical 79 words with no navigation leaking in, so the looser setting
    costs nothing where precision was actually working.

    Tables are kept for the same reason: dropping them cost ~20 % of the usable
    words on a consultancy homepage (442 → 353), German service lists being
    commonly tabular.

    ``deduplicate`` is deliberately left off. It is backed by a process-wide
    LRU cache, so enabling it would make one page's output depend on which
    pages happened to be crawled before it in the same process — a
    non-deterministic result across parallel workers.

    The page is parsed whole. An earlier 400 KB input cap was removed after it
    destroyed a Verband site: at 1 MB of source the cut landed inside an
    unclosed element, the parser swallowed everything after it, and a page with
    2,978 words of body text extracted to nothing — from both trafilatura and
    the fallback, since the truncated source was handed to both. It was not
    even faster: malformed truncated markup took trafilatura 0.25 s against
    0.14 s for the whole document. At the fetcher's 5 MB ceiling selectolax
    needs 0.05 s and trafilatura 0.28 s, so that ceiling is the only cap
    required.

    Args:
        html: Decoded page source.
        url: Page URL, passed to trafilatura as a hint. Optional.

    Returns:
        Main text with normalised whitespace, or the plain body text when
        trafilatura finds nothing (a page that is one big ``<div>`` soup still
        has words worth classifying). Empty string when there is no text at
        all. Never raises — one unusable page must not abort a crawl.
    """
    if not html or not html.strip():
        return ""

    try:
        text = trafilatura.extract(
            html,
            url=url or None,
            include_comments=False,
            include_tables=True,
        )
    except Exception as exc:  # noqa: BLE001 — third-party parser, any failure
        logger.warning(f"trafilatura failed on {url or 'a page'}: {exc}")
        text = None

    if not text or not text.strip():
        logger.debug(f"trafilatura found no main text on {url or 'a page'}; falling back")
        return body_text_fallback(html)

    return _normalise(text)


def body_text_fallback(html: str) -> str:
    """Return the page's plain body text, script and style removed.

    The safety net under :func:`extract_main_text`. trafilatura returns nothing
    on pages with no recognisable article structure — single-page sites built
    entirely from styled ``<div>`` blocks are the common case here — and those
    pages still describe a business.

    Args:
        html: Decoded page source.

    Returns:
        Whitespace-normalised visible text, or an empty string.
    """
    return parse_structure(html).body_text


def cap_words(text: str, max_words: int) -> str:
    """Truncate *text* to *max_words* words, keeping its line structure.

    Applied per section when assembling a document, so one verbose services
    page cannot crowd out the rest.

    Line breaks are preserved deliberately. Flattening them here looked
    harmless and was not: the assembler measures repetition over paragraphs, so
    a section arriving as one long line became one indivisible unit, and a
    municipal site whose extracted text was its cookie-consent banner — the
    same DSGVO paragraphs repeated seven times — scored as the richest document
    in the sample instead of being rejected.

    Args:
        text: Text to cap.
        max_words: Maximum number of words to keep. Values below 1 yield "".

    Returns:
        The text unchanged when it already fits, otherwise its first
        *max_words* words with the original line breaks between them.
    """
    if max_words < 1:
        return ""
    if len(text.split()) <= max_words:
        return text

    kept: list[str] = []
    budget = max_words
    for line in text.splitlines():
        words = line.split()
        if not words:
            continue
        if len(words) >= budget:
            kept.append(" ".join(words[:budget]))
            break
        kept.append(" ".join(words))
        budget -= len(words)
    return "\n".join(kept)


def _normalise(text: str) -> str:
    """Trim every line, drop skip-links, and collapse blank-line runs.

    Args:
        text: Raw trafilatura output.

    Returns:
        Normalised text with no leading or trailing whitespace.
    """
    text = _SKIPLINK_RE.sub("", text)
    text = _EDGE_SPACE_RE.sub("", text)
    return _BLANK_RUN_RE.sub("\n\n", text).strip()
