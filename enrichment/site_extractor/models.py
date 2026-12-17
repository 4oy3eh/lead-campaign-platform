#!/usr/bin/env python3
"""Data contracts for the compact site extractor.

Pure dataclasses — no Qt, no network, no database. Every other module in
:mod:`enrichment.site_extractor` speaks in these types, which is what lets the
extraction core be unit-tested offline against saved HTML fixtures.

The output contract is :class:`CompactSiteDoc`: one dense, structured document
per website, small enough to embed or hand to an LLM whole.
"""
from __future__ import annotations

import hashlib
import logging
from dataclasses import dataclass, field, fields

logger = logging.getLogger(__name__)

# Roles a discovered internal link can play. Ordered by how much the page
# behind it says about what the business actually does — the crawler spends
# its page budget from the front of this tuple.
TARGET_ROLES: tuple[str, ...] = ("impressum", "leistungen", "ueber_uns", "kontakt")

# Status values a CompactSiteDoc can carry.
STATUS_OK = "ok"
STATUS_EMPTY = "empty"
STATUS_DEAD = "dead"
STATUS_JUNK = "junk"


@dataclass(frozen=True)
class ExtractConfig:
    """Tuning knobs for one extraction run.

    Attributes:
        fetch_timeout: Per-request timeout in seconds, passed to the fetcher.
        signal_threshold_words: Minimum signal score for a finished document to
            count as ``ok`` rather than ``empty``. Was 40, from a sample of 30
            live sites in which nothing landed between 2 and 148. The cache
            fills that gap, and the answer it gives is that a word count does
            not separate these two populations at all. All 70 documents the old
            threshold rejected were read: 38 place a company in a taxonomy and
            32 do not, and the two overlap across the entire range.

                score  carries a trade            carries nothing
                   32  "Cafe Beispiel | Muster"   "Hier entsteht eine neue
                   31  "Probe CNC Drehtechnik"     Homepage" (twice, 32)
                   25  "Espressobar, Aperitivo"   "Hello world!" (26, WordPress)
                   18  "Gasthof Hotel Musterhof"  "Weiterleitung..." (15)
                    9  "Weinversand, Wein online" "Plesk default page" (14)
                    6  "vonM. Fashion Shoes"      "Domain nicht verfuegbar" (9)
                    5  "Tanzschule - Tanzkurse"   "Plesk Obsidian 18.0.79" (4)

            A title alone carries an industry code, so no cut inside that range
            can be defended — every one of them deletes real companies to
            remove noise the classifier would have scored low anyway. 5 is
            where documents stop carrying words rather than where they stop
            being classifiable: below it the corpus holds only version strings,
            "Redirecting...", "Herzlich Willkommen!" and empty text, and above
            it sits the thinnest classifiable document in 1,815. Set there
            because the costs are not symmetric — dropping a document deletes a
            company permanently, keeping one costs a low classifier score. It
            rescues 38 companies at the price of 16 noisy documents.
        render_threshold_words: Below this many words of homepage main text the
            page is treated as a JavaScript shell and escalated to a browser.
            A separate knob from the one above, because it measures a different
            quantity — one page's text, not a whole assembled document — and
            sharing a value made the gate misfire: at 40 it escalated 2 of 26
            live sites that were simply short but real (21 and 30 words), while
            actual shells came in at 10 words and under. 15 sits in that gap.
        max_target_pages: Hard cap on internal pages fetched after the
            homepage. Bounds both runtime and politeness on large sites.
        max_leistungen_words: Word cap for the services section of the
            assembled document.
        max_section_chars: Character cap applied to every assembled section, so
            one bloated page cannot dominate the document.
        use_playwright: Feature flag for browser escalation. When False the
            extractor is pure HTTP and never touches Playwright.
        drop_home_when_covered: Omit the homepage from the rendered text when
            title, meta, headings and one of the services/about pages already
            cover the site. Off by default, on evidence: measured over 100
            documents where the rule fires, 62 % of the homepage's vocabulary
            appears nowhere else in the document — including the words that
            identify the trade, like ``Abrollcontainer`` and ``Baugruben`` on
            an earthworks contractor. It saves 670 tokens per document, worth
            about $21 across the whole corpus, which is a bad trade for that
            much vocabulary. Turn it on only when the embedding model's input
            limit makes truncation the bigger loss.
        cache_ttl_days: A cached document older than this is re-crawled.
    """

    fetch_timeout: int = 20
    signal_threshold_words: int = 5
    render_threshold_words: int = 15
    max_target_pages: int = 4
    max_leistungen_words: int = 800
    max_section_chars: int = 6_000
    use_playwright: bool = False
    drop_home_when_covered: bool = False
    cache_ttl_days: int = 30


def config_from_mapping(values: object) -> ExtractConfig:
    """Build an :class:`ExtractConfig` from a plain mapping.

    Takes a mapping rather than a ConfigManager on purpose: this module is the
    pure core and must not import the application's configuration layer, which
    would make it untestable without the app. A caller wires the two together::

        config_from_mapping(config.settings.extractor.model_dump())

    Unknown keys are ignored and unreadable values fall back to the default, so
    a hand-edited config.json cannot stop the extractor from starting.

    Args:
        values: Mapping of field name to value; anything else yields defaults.

    Returns:
        A config with every recognised value applied.
    """
    if not isinstance(values, dict):
        return ExtractConfig()

    defaults = ExtractConfig()
    kwargs: dict[str, object] = {}
    for spec in fields(ExtractConfig):
        if spec.name not in values:
            continue
        fallback = getattr(defaults, spec.name)
        coerced = _coerce(values[spec.name], type(fallback))
        if coerced is None:
            logger.warning(
                f"Ignoring unusable extractor.{spec.name}="
                f"{values[spec.name]!r}; using {fallback!r}"
            )
            continue
        kwargs[spec.name] = coerced
    return ExtractConfig(**kwargs)


def _coerce(raw: object, expected: type) -> object | None:
    """Convert a config value to *expected*, or None when it cannot be trusted.

    Booleans are handled explicitly rather than through ``bool(raw)``, which is
    a trap here: ``bool("false")`` is True, so a hand-edited config.json
    holding the string "false" would silently switch the browser *on* — the
    single most expensive setting in this module.

    Args:
        raw: Value as read from the configuration file.
        expected: Type of the corresponding dataclass field.

    Returns:
        The converted value, or None when it should be ignored.
    """
    if expected is bool:
        if isinstance(raw, bool):
            return raw
        if isinstance(raw, str):
            lowered = raw.strip().lower()
            if lowered in ("true", "yes", "on", "1"):
                return True
            if lowered in ("false", "no", "off", "0"):
                return False
        return None
    # bool is a subclass of int, so True would sail through an int field as 1.
    if isinstance(raw, bool):
        return None
    if isinstance(raw, expected):
        return raw
    try:
        return expected(raw)
    except (TypeError, ValueError):
        return None


@dataclass(frozen=True)
class PageFetch:
    """One retrieved page.

    Attributes:
        url: URL that was requested.
        final_url: URL after all redirects.
        html: Decoded page source. Always ``str`` — decoding is the fetcher's
            job, so parsers never re-guess an encoding.
        method: How it was retrieved — ``'http'`` or ``'playwright'``.
    """

    url: str
    final_url: str
    html: str
    method: str = "http"


@dataclass(frozen=True)
class PageStructure:
    """Cheap structural signals lifted from a single page.

    Produced by :func:`enrichment.site_extractor.parse.parse_structure` before
    any expensive main-text extraction runs, so the crawler can decide what to
    do next while it still has only one page in hand.

    Attributes:
        title: Contents of ``<title>``.
        meta_description: ``<meta name="description">`` content.
        jsonld_types: schema.org ``@type`` values found in JSON-LD blocks.
        headings: H1-H3 texts in document order.
        body_text: Whitespace-normalised visible text of the whole body, with
            script/style stripped. A coarse signal — the precise main text
            comes from the content module.
    """

    title: str = ""
    meta_description: str = ""
    jsonld_types: tuple[str, ...] = ()
    headings: tuple[str, ...] = ()
    body_text: str = ""

    @property
    def word_count(self) -> int:
        """Number of whitespace-separated words in :attr:`body_text`."""
        return len(self.body_text.split())


@dataclass(frozen=True)
class CompactSiteDoc:
    """One compact, structured document describing a company website.

    This is the module's deliverable: dense enough to embed or feed to an LLM
    whole, and cheap enough to store one row per website.

    Attributes:
        website: Cache key — the ``companies.website`` value as stored.
        final_url: Homepage URL after redirects.
        title: Homepage ``<title>``.
        meta_description: Homepage meta description.
        jsonld_types: schema.org types declared on the homepage.
        home: Main text of the homepage itself, capped. Kept separately from
            :attr:`leistungen` because it is usually the densest single
            statement a company makes about what it does — folding it into the
            services slot meant it was discarded outright whenever a services
            page existed, which is most of the time.
        impressum: Condensed Impressum facts (legal form, activity, register).
        leistungen: Text of the services/products page, capped.
        ueber_uns: About-us text, capped.
        headings: Homepage H1-H3.
        assembled_text: The rendered document (see :mod:`.assemble`).
        signal_score: Word count of :attr:`assembled_text` — the measure of
            whether anything meaningful was found.
        fetch_method: ``'http'`` or ``'playwright'``.
        pages_used: URLs that actually contributed content.
        content_hash: sha256 of :attr:`assembled_text`; the cache invalidation
            key, so an unchanged site does not churn downstream embeddings.
        language: ISO 639-1 code of :attr:`assembled_text`, or "" when it
            could not be read. Recorded for the consumer, never used to
            judge the document — see :func:`.assemble.detect_language`.
        status: One of ``ok`` / ``empty`` / ``dead`` / ``junk``.
    """

    website: str
    final_url: str = ""
    title: str = ""
    meta_description: str = ""
    jsonld_types: tuple[str, ...] = ()
    home: str = ""
    impressum: str = ""
    leistungen: str = ""
    ueber_uns: str = ""
    headings: tuple[str, ...] = ()
    assembled_text: str = ""
    signal_score: int = 0
    fetch_method: str = "http"
    pages_used: tuple[str, ...] = ()
    content_hash: str = ""
    language: str = ""
    status: str = STATUS_EMPTY

    def to_row(self) -> dict[str, object]:
        """Return the subset persisted as scalar columns in the cache table.

        The full document is stored separately as JSON; these are the fields
        worth querying and indexing on.

        Returns:
            Mapping of column name to value for ``site_crawl_cache``.
        """
        return {
            "website": self.website,
            "final_url": self.final_url,
            "content_hash": self.content_hash,
            "signal_score": self.signal_score,
            "fetch_method": self.fetch_method,
            "language": self.language,
            "status": self.status,
        }


def content_hash(text: str) -> str:
    """Return the sha256 hex digest of *text*.

    Used as the cache invalidation key: identical assembled text means nothing
    downstream needs recomputing, whatever changed in the site's markup.

    Args:
        text: Assembled document text.

    Returns:
        64-character lowercase hex digest. Empty text hashes like any other
        string, so callers never have to special-case it.
    """
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


@dataclass
class TargetLinks:
    """Internal links worth following, one best candidate per role.

    Mutable by design: :func:`~enrichment.site_extractor.parse.discover_target_links`
    fills it while scanning anchors, keeping the first (highest-priority) hit
    for each role.

    Attributes:
        by_role: Role from :data:`TARGET_ROLES` to absolute URL.
    """

    by_role: dict[str, str] = field(default_factory=dict)

    def offer(self, role: str, url: str) -> None:
        """Record *url* for *role* unless that role is already filled.

        Args:
            role: One of :data:`TARGET_ROLES`.
            url: Absolute, same-site URL.
        """
        if role not in self.by_role:
            self.by_role[role] = url

    def ordered(self, limit: int) -> tuple[str, ...]:
        """Return up to *limit* URLs in :data:`TARGET_ROLES` priority order.

        Args:
            limit: Maximum number of URLs to return.

        Returns:
            Deduplicated URLs — a site whose "Kontakt" and "Impressum" point at
            the same page yields it once, so the budget is not wasted.
        """
        seen: set[str] = set()
        picked: list[str] = []
        for role in TARGET_ROLES:
            url = self.by_role.get(role)
            if url and url not in seen:
                seen.add(url)
                picked.append(url)
            if len(picked) >= limit:
                break
        return tuple(picked)
