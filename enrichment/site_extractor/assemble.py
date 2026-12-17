#!/usr/bin/env python3
"""Assemble the compact document and judge whether it says anything.

Pure functions over already-extracted text — no network, no database, no Qt.
Two responsibilities: build the dense ``assembled_text`` block from a homepage
and its target pages, and decide honestly whether that block is worth
classifying on.

The second one is where the real work is. Word count alone is not merely a
weak signal, it is an inverted one: in a random live sample the single highest
word count belonged to a broken CodeIgniter site emitting the same PHP error
backtrace dozens of times. Ranked by length it would have gone to the front of
the classification queue and taught the classifier about ``core/URI.php``.
Every detector below was written against a site that actually occurred.
"""
from __future__ import annotations

import logging
import re
from collections.abc import Callable
from urllib.parse import urlparse

from enrichment.site_extractor.content import cap_words
from enrichment.site_extractor.models import (
    STATUS_EMPTY,
    STATUS_JUNK,
    STATUS_OK,
    CompactSiteDoc,
    ExtractConfig,
    PageStructure,
    content_hash,
)

logger = logging.getLogger(__name__)

# Phrases that mean the page is a placeholder for a business, not a business.
_PARKED_MARKERS = (
    "diese domain steht zum verkauf",
    "domain steht zum verkauf",
    "domain zu verkaufen",
    "this domain is for sale",
    "buy this domain",
    "domain parking",
    "webseite im aufbau",
    "seite im aufbau",
    "website under construction",
    "coming soon",
    # Added from the Overture pilot (2026-10-11), each checked against all
    # 1,796 cached ok documents: every document carrying them was a dead
    # hosting contract or a parking template, nothing else. STRATO's notice
    # for an expired contract, in eight languages, of which these match two
    # plus the title:
    "domain not available",
    "website is currently not available",
    "zur zeit nicht erreichbar",
    # The KV-GmbH parking template ("Domain seminare-beispiel.example kaufen?").
    "am kauf der domain",
    "ähnliche suchbegriffe für",
    "produkte zum begriff",
)

# Domain marketplaces a parked domain redirects to. The landing page there is
# a sales form long enough to clear _MAX_JUNK_SCORE (schlafplatz-beispiel.example scored
# 549), so the redirect target is the evidence, not the text. In the cache
# every document whose homepage ended on one of these was a domain for sale.
_PARKING_HOSTS = (
    "sedo.com", "sedoparking.com", "dan.com", "afternic.com", "domainname.de",
    "parkingcrew.net", "bodis.com", "above.com", "hugedomains.com",
    "undeveloped.com", "domainmarkt.de",
)

# Bot walls and interstitials: a page was served, but not the site's own.
_BLOCKWALL_MARKERS = (
    "attention required",
    "client challenge",
    "checking your browser",
    "enable javascript and cookies to continue",
    "bitte aktivieren sie javascript",
    "please enable javascript",
    "access denied",
    "zugriff verweigert",
    # From the Overture pilot, checked like the parked additions above. The
    # bare word "sicherheitsprüfung" stays out: an IT contractor uses it for
    # its maintenance service (see _BOILERPLATE_MARKERS).
    "vor automatisierten zugriffen",
    "prüfen kurz ihren browser",
    # Anubis, a proof-of-work wall in front of small sites.
    "making sure you're not a bot",
    "proof-of-work",
)

# Server-side error output leaking into the page body. The Fahrradhostel site
# that inspired this shipped 1,304 words of exactly these.
_ERRORDUMP_MARKERS = (
    "a php error was encountered",
    "backtrace:",
    "stack trace:",
    "fatal error:",
    "parse error:",
    # Some templates render PHP's output with a space before the colon, which
    # is how one site shipped "Fatal error : Array and string offset access
    # syntax with curly braces is no longer supported" as its whole homepage
    # and came out ok. The colon is kept, because "fatal error" on its own is
    # something a real page can say.
    "backtrace :",
    "stack trace :",
    "fatal error :",
    "parse error :",
    "warning: mysql",
    "traceback (most recent call last)",
    "call to undefined",
    "undefined variable",
    "sql syntax",
)

# GDPR consent dialogs. On sites whose banner blocks the page until it is
# accepted, the only text a crawler can reach is the dialog itself — a
# municipal site produced 144 lines of DSGVO boilerplate and nothing about the
# municipality.
_CONSENT_MARKERS = (
    "einwilligung",
    "aufbewahrungsfrist",
    "rechtsgrundlage",
    "dsgvo",
    "personenbezogene",
    "cookies akzeptieren",
    "datenschutzerklärung",
    "pixel-tag",
    "verarbeitung ihrer daten",
    "diesem dienst gehören",
    "externer medien",
)
# Judging this by marker *presence* was wrong, and a live run proved it: a
# brewery with an excellent product description and a bakery with eighteen
# branches were both thrown out, because their Impressum pages legitimately say
# "Einwilligung" and "personenbezogene Daten" — as every thorough German
# Impressum does. What separates a banner that replaced the page from a page
# that merely mentions privacy is *dominance*.
_MIN_CONSENT_MARKERS = 5

# A domain that has been taken over and now serves gambling spam under the
# company's name. This was left alone when it was one site in 1,815 — a
# detector fitted to a single example is worth less than the risk it carries.
# It is now six, found across two independent samples, and they are not what
# the earlier note assumed:
#
#   tischlerei-nord.example    Indonesian slot spam, 4 terms
#   metallbau-sued.example     German casino affiliate page, 4 terms
#   autohaus-west.example        Russian casino mirror, 3 terms
#   elektro-ost.example       German online-slot review page, 3 terms
#   malerbetrieb-mitte.example  Indonesian gaming portal, 0 terms (missed)
#   dachdecker-land.example  Indonesian gaming portal, 0 terms (missed)
#
# Two of the six are in fluent German, which is why the document's language is
# recorded but never used as a verdict: it would have missed those two and
# deleted a Dutch motorcycle hostel on a .de domain, a French hotel, a Spanish
# jeweller and a Turkish parts maker, all real.
#
# Three distinct terms is the threshold. Measured over 1,803 documents, twelve
# carry any of this vocabulary at all: the four above hold three or four terms
# each, and the remaining eight hold exactly one — "Terminslot" at a hairdresser
# and a tax adviser, "Zeitslot" at a district council. Nothing sits at two.
# Matching is word-bounded for the same reason.
_SPAM_MARKERS = (
    "slot", "casino", "kasino", "gacor", "situs", "jackpot", "judi",
    "taruhan", "togel", "bandar", "poker", "freispiele",
    "зеркало", "казино",
)
# The left boundary is what does the work: the false positives are
# "Terminslot" at a hairdresser and "Zeitslot" at a district council, never
# a suffix. The right side has to admit plurals, because the spam writes
# "Slots", "Jackpots" and "Freispiele" — requiring a boundary there scored
# two of the four hijacked domains at 2 instead of 4.
_SPAM_RE = re.compile(
    r"(?<![\w\u0400-\u04ff])(" + "|".join(_SPAM_MARKERS) + r")(?:s|es|n)?"
    r"(?![\w\u0400-\u04ff])",
    re.IGNORECASE,
)
_MIN_SPAM_MARKERS = 3

# Template expressions that reached the browser unrendered: the page's own
# JavaScript never ran, so its visible text is markup rather than content.
# Seen on a municipal site whose headings were literally "{{ item.name }}".
_PLACEHOLDER_RE = re.compile(
    r"\{\{[^{}]{1,60}\}\}|\{%[^{}%]{1,60}%\}|\$\{[^{}]{1,60}\}"
)

# Chrome that is never a business description: cookie dialogs, bot-wall
# notices, loading and redirect screens, template filler. These units are
# *removed from the document* rather than used to reject it — the shape C4
# uses, and the reason FineWeb can filter 15 trillion tokens of web text
# without deleting every page that mentions a cookie policy. Rejecting the
# document was what cost this module twelve real companies; a pharmacy with
# 440 words of service catalogue does not stop being a pharmacy because one
# heading says "Sie haben kein Javascript aktiviert".
#
# Removing it also improves what gets embedded, which is the larger prize:
# 6.6 % of the corpus's words were cookie boilerplate, up to 655 words on a
# single document.
#
# Every phrase here was checked against all 1,803 cached and live documents
# before being adopted, because a marker that is chrome on one site is trade
# vocabulary on another. Two candidates were rejected on that evidence:
#
#   "javascript"          a web agency's "Kenntnisse in PHP, MySQL,
#                         JavaScript, HTML5 und CSS" — the words that place it
#                         in the taxonomy. C4 strips this line; we cannot.
#   "sicherheitsprüfung"  an IT contractor's maintenance description.
#
# So the JavaScript entries are whole notices, never the bare word.
_BOILERPLATE_MARKERS = (
    # Cookie and privacy dialogs, including C4's POLICY_SUBSTRINGS. The three
    # German verb forms cover 24, 30 and 15 sites in the corpus respectively;
    # the longer "diese website verwendet cookies" they replace was redundant.
    "verwenden cookies",
    "verwendet cookies",
    "nutzen cookies",
    "cookie-einstellungen",
    "cookies akzeptieren",
    "alle akzeptieren",
    "privacy policy",
    "cookie policy",
    "terms of use",
    "uses cookies",
    "use of cookies",
    "use cookies",
    # Bot walls and "switch JavaScript on" interstitials.
    "aktivieren sie javascript",
    "javascript ist erforderlich",
    "javascript wird benötigt",
    "javascript deaktiviert",
    "javascript ist in ihrem browser deaktiviert",
    "javascript is disabled",
    "please enable javascript",
    "enable javascript and cookies to continue",
    "kein javascript aktiviert",
    "ohne javascript",
    "unterstützt leider kein javascript",
    "checking your browser",
    "sicherheitsüberprüfung",
    # Loading, waiting and redirect screens.
    "wird geladen",
    "einen moment bitte",
    "bitte warten",
    "sie werden weitergeleitet",
    "redirecting",
    # Template filler. C4 drops the whole document on this; that would take
    # the Wyndham hotel with it, whose sample security question happens to
    # contain "long question lorem ipsum dolor".
    "lorem ipsum",
)


# Headings are joined onto one line by render_text, so the joiner has to be
# shared: a dominance test that treated that line as a single unit would read a
# navigation eaten by an unrendered template as one damaged unit out of a
# hundred. Measured on the hijacked domain below, per-heading granularity moves
# its placeholder share from 0.03 to 0.20 — the difference between invisible
# and dominant.
HEADING_JOINER = " | "

# How much of a document a marker family has to occupy before it is allowed to
# delete the document. Measured over the 1,815 cached crawls, per heading-level
# unit (see text_units), separately for each of the three tests that use it:
#
#   test                 real companies caught     genuine junk        gap
#   marker families      <= 0.091 (25 documents)   >= 0.200 (16 docs)  2.2x
#   unrendered_template  <= 0.133 (4 documents)    >= 0.200 (1 doc)    1.5x
#   consent, off-section <= 0.138 (6 documents)    >= 0.211 (1 doc)    1.5x
#
# 0.17 is the geometric midpoint of the widest-overlapping pair, so every one
# of those populations clears it by at least 1.18x on the junk side and 1.23x
# on the company side. Presence alone was what the three marker tests used
# before, and an audit of the whole cache showed what that cost: 12 of the 14
# junk verdicts read by hand were real companies — a Wyndham hotel scoring
# 1,910, two Fitness First gyms, four pharmacies, a Rossmann branch, an
# electrical contractor, a bakery, a cinema — each thrown out for one bot-wall
# phrase, one cookie sentence or one leaked template expression in an otherwise
# full document.
_MIN_JUNK_SHARE = 0.17

# A parked domain and a bot wall are pages with nothing else on them, so a high
# score is direct evidence against both verdicts. Every one of the 16 genuine
# parked/blocked documents in the cache scored 107 or less; the false positives
# above ran from 219 to 1,910. 150 sits between, 1.4x clear on either side.
#
# It deliberately does not apply to error_dump, where the evidence points the
# other way: volume is that family's failure mode. The Fahrradhostel site the
# detector was written for shipped 1,304 words of PHP backtraces, and ranked by
# length it would have led the classification queue.
_MAX_JUNK_SCORE = 150


def assemble_document(
    website: str,
    final_url: str,
    structure: PageStructure,
    home_text: str,
    sections: dict[str, str],
    pages_used: tuple[str, ...] = (),
    fetch_method: str = "http",
    config: ExtractConfig | None = None,
) -> CompactSiteDoc:
    """Build the :class:`CompactSiteDoc` for one website.

    Args:
        website: Cache key — the stored ``companies.website`` value.
        final_url: Homepage URL after redirects.
        structure: Parsed homepage structure.
        home_text: Main text of the homepage.
        sections: Extracted text per role (``impressum``, ``leistungen``,
            ``ueber_uns``); missing roles are simply absent.
        pages_used: URLs that contributed content.
        fetch_method: ``'http'`` or ``'playwright'``.
        config: Caps and thresholds; defaults are used when omitted.

    Returns:
        A fully populated document whose ``status`` has already been judged.
    """
    cfg = config or ExtractConfig()

    impressum = condense_impressum(sections.get("impressum", ""))
    # The homepage keeps its own slot. It used to be only a stand-in for a
    # missing services page, which meant it was thrown away entirely whenever
    # one existed — and on a live Verband site that traded a description of the
    # organisation for the terms and conditions of its seminar booking form.
    home = cap_words(home_text, cfg.max_leistungen_words)
    leistungen = cap_words(sections.get("leistungen", ""), cfg.max_leistungen_words)
    ueber_uns = cap_words(sections.get("ueber_uns", ""), cfg.max_leistungen_words)

    text = render_text(
        title=structure.title,
        meta=structure.meta_description,
        home=home,
        leistungen=leistungen,
        ueber_uns=ueber_uns,
        headings=structure.headings,
        max_section_chars=cfg.max_section_chars,
        drop_home_when_covered=cfg.drop_home_when_covered,
    )
    score = signal_score(text)

    return CompactSiteDoc(
        website=website,
        final_url=final_url,
        title=structure.title,
        meta_description=structure.meta_description,
        jsonld_types=structure.jsonld_types,
        home=home,
        impressum=impressum,
        leistungen=leistungen,
        ueber_uns=ueber_uns,
        headings=structure.headings,
        assembled_text=text,
        signal_score=score,
        fetch_method=fetch_method,
        pages_used=pages_used,
        content_hash=content_hash(text),
        language=detect_language(text),
        status=(STATUS_JUNK if parked_by_redirect(final_url)
                else judge_status(text, score, cfg)),
    )


def home_is_covered(
    title: str,
    meta: str,
    headings: str,
    leistungen: str,
    ueber_uns: str,
) -> bool:
    """Report whether the homepage text adds nothing the rest does not carry.

    The homepage is the longest section and the least distinctive prose in the
    document, so dropping it where the sharper sections already describe the
    business is the cheapest token saving available — and tokens matter,
    because an embedding model that caps input at 2,048 truncates the tail of
    anything longer.

    It is only dropped when the page is covered from several directions at
    once: an identifying title, a meta description, headings, and at least one
    of the two pages a company writes about itself. Any one of those missing
    and the homepage stays, because it is the only section present on every
    single site.

    Args:
        title: Homepage title.
        meta: Homepage meta description.
        headings: Rendered H1-H3 line.
        leistungen: Services page text.
        ueber_uns: About page text.

    Returns:
        True when the homepage may be omitted.
    """
    return bool(
        title.strip()
        and meta.strip()
        and headings.strip()
        and (leistungen.strip() or ueber_uns.strip())
    )


def render_text(
    title: str,
    meta: str,
    home: str,
    leistungen: str,
    ueber_uns: str,
    headings: tuple[str, ...],
    max_section_chars: int = 6_000,
    drop_home_when_covered: bool = False,
) -> str:
    """Render the labelled, fixed-order document block.

    One ``LABEL: value`` line per field, in a stable order, so two crawls of an
    unchanged site produce byte-identical text and therefore the same
    ``content_hash``. Empty fields are omitted rather than emitted blank — a
    label with nothing after it is a token spent on nothing.

    Sections run densest first, measured over 767 live documents as the share
    of each section's vocabulary unique to one document: TITLE 36 %, META 22 %,
    H1-H3 20 %, LEISTUNGEN 18 %, UEBER 17 %, HOME 16 %, IMPRESSUM 12 %. Order
    matters because a consumer with a token limit truncates the tail, and
    ``gemini-embedding-001`` caps a single input at 2,048 tokens while the
    median document runs about 1,400 and the 90th percentile 3,200.

    The homepage can be dropped when :func:`home_is_covered` says the sharper
    sections already carry the site, but that is **off by default**. Measured
    over 100 documents where the rule fires, 62 % of the homepage's vocabulary
    appears nowhere else in the document — including the words that name the
    trade. It is only worth turning on when the embedding model's input limit
    makes truncation the bigger loss.

    Two things are deliberately absent, and for the same reason: this text is
    what gets embedded, and an embedding pays per token for every word that
    does not help tell one company from another.

    schema.org types, because measured over 1,000 sites they are
    overwhelmingly generic (``WebSite``, ``WebPage``, ``BreadcrumbList``), with
    an industry-bearing type on roughly 6 %, and 3 % unique vocabulary.

    The Impressum, because it answers "who is this legally", not "what do they
    do". It is the least distinctive prose in the document — 12 % unique
    vocabulary — while occupying 31 % of its length, and dropping it cuts the
    median document by 37 %.

    Both are still fetched and still stored, on
    :attr:`CompactSiteDoc.jsonld_types` and :attr:`CompactSiteDoc.impressum`.
    The Impressum in particular is the input for CEO and company-name
    extraction, and a later classifier can compose any text it likes from the
    stored sections — this function renders one view of the document, not the
    document itself.

    Args:
        title: Homepage title.
        meta: Homepage meta description.
        home: Main text of the homepage.
        leistungen: Text of the services page.
        ueber_uns: About text.
        headings: Homepage H1-H3.
        max_section_chars: Per-section character cap.
        drop_home_when_covered: Omit the homepage when the sharper sections
            already cover the site. Off by default — see
            :class:`ExtractConfig`.

    Returns:
        The assembled block, or "" when every field is empty.
    """
    heading_line = HEADING_JOINER.join(drop_boilerplate(list(headings)))
    if drop_home_when_covered and home_is_covered(
        title, meta, heading_line, leistungen, ueber_uns
    ):
        home = ""

    fields: list[tuple[str, str]] = [
        ("TITLE", title),
        ("META", meta),
        ("H1-H3", heading_line),
        ("LEISTUNGEN", leistungen),
        ("UEBER", ueber_uns),
        ("HOME", home),
    ]
    lines = []
    for label, value in fields:
        cleaned = _clean_section(value)
        if cleaned:
            lines.append(f"{label}: {cleaned[:max_section_chars]}")
    return "\n".join(lines)


def drop_boilerplate(units: list[str]) -> list[str]:
    """Remove the units that are page chrome rather than content.

    See :data:`_BOILERPLATE_MARKERS` for what counts and why the list is
    phrase-based rather than word-based.

    Args:
        units: Paragraphs or headings, in document order.

    Returns:
        The units that say something about the business.
    """
    kept = []
    for unit in units:
        lowered = unit.lower()
        if any(marker in lowered for marker in _BOILERPLATE_MARKERS):
            continue
        kept.append(unit)
    return kept


def _clean_section(value: str) -> str:
    """Flatten one section onto a line, dropping its boilerplate paragraphs.

    Args:
        value: Section text.

    Returns:
        Single-line text, or "" when the section was nothing but chrome.
    """
    if not value or not value.strip():
        return ""
    parts = drop_boilerplate(_one_line(value).split(" / "))
    return " / ".join(part for part in parts if part.strip())


def _one_line(value: str) -> str:
    """Flatten *value* onto a single line, keeping paragraph boundaries visible.

    Section text arrives with newlines from trafilatura, but the document is
    parsed line-by-line by :func:`signal_score` and the repetition detector.
    Leaving raw newlines in would make one section look like many lines and
    corrupt both measurements.

    Args:
        value: Section text.

    Returns:
        Single-line text with paragraph breaks rendered as " / ".
    """
    parts = [" ".join(line.split()) for line in value.splitlines()]
    return " / ".join(part for part in parts if part)


def segments(text: str) -> list[str]:
    """Split *text* into the units repetition is measured over.

    Lines first, then each line on the ``" / "`` that :func:`_one_line` uses
    to join paragraphs. Measuring whole lines alone would miss the common
    case: a municipal site repeated one error message eight times *inside*
    its services section, which the document renders as a single line — the
    repetition was invisible until the paragraphs were recovered.

    Args:
        text: Assembled document text.

    Returns:
        Non-empty, stripped segments in document order.
    """
    found: list[str] = []
    for line in text.splitlines():
        for part in line.split(" / "):
            stripped = part.strip()
            if stripped:
                found.append(stripped)
    return found


def text_units(text: str) -> list[str]:
    """Split *text* into the units every dominance test is measured over.

    :func:`segments` recovers paragraphs but leaves the ``H1-H3`` line whole,
    because :func:`render_text` joins headings with ``" | "`` rather than the
    paragraph separator. That matters: an unrendered template eats the
    navigation first, so measuring per segment counted a hijacked domain's
    eleven leaked template expressions as one damaged unit in twenty-nine —
    a share of 0.03, indistinguishable from a real gym with one. Per heading
    the same document measures 0.20, and the two populations separate.

    Args:
        text: Assembled document text.

    Returns:
        Non-empty, stripped units in document order.
    """
    found: list[str] = []
    for segment in segments(text):
        for part in segment.split(HEADING_JOINER):
            stripped = part.strip()
            if stripped:
                found.append(stripped)
    return found


def detect_language(text: str) -> str:
    """Return the ISO 639-1 code of *text*, or "" when it cannot be read.

    Recorded on the document, never used to judge it. Measured over 1,803
    documents the corpus is 95 % German and 3 % English, and the remaining 30
    are almost all real: a Dutch motorcycle hostel on a .de domain in the
    border region, a French hotel, a Spanish jeweller, a Turkish parts maker,
    and a dozen misreadings of documents too short to classify — a two-word
    title came out Danish. Rejecting on language would have cost all of those
    and still missed the two hijacked domains that serve their spam in German.

    It is stored because the consumer needs it: a WZ classifier handed Dutch or
    Indonesian text should know that before it assigns a German industry code.

    Args:
        text: Assembled document text.

    Returns:
        Language code such as ``de`` or ``en``; "" for empty text or when the
        detector is unavailable.
    """
    if not text.strip():
        return ""
    try:
        import py3langid
    except ImportError:  # optional dependency; the document is still usable
        logger.debug("py3langid is not installed; language left unset")
        return ""
    try:
        code, _ = py3langid.classify(text)
    except (ValueError, TypeError) as exc:
        logger.warning(f"Language detection failed: {exc}")
        return ""
    return str(code)


def signal_score(text: str) -> int:
    """Score how much the document actually says, in usable words.

    Not a plain word count: a repeated segment contributes once, because a page
    that says one thing forty times has said one thing. That single rule
    separated every junk site in the live sample from every real one.

    Args:
        text: Assembled document text.

    Returns:
        Number of words across deduplicated segments.
    """
    seen: set[str] = set()
    total = 0
    for segment in segments(text):
        if segment in seen:
            continue
        seen.add(segment)
        total += len(segment.split())
    return total


def unique_line_ratio(text: str) -> float:
    """Return the share of segments that are distinct.

    Diagnostic only: no verdict is based on it any more (see
    :func:`detect_junk`). Kept because it is the measurement that showed the
    repetition verdict had to go, and the one to re-run before any future
    threshold is proposed.

    Args:
        text: Assembled document text.

    Returns:
        Ratio in ``[0, 1]``; 1.0 for fewer than two segments, since a single
        segment cannot repeat itself.
    """
    found = segments(text)
    if len(found) < 2:
        return 1.0
    return len(set(found)) / len(found)


def detect_junk(text: str, score: int | None = None) -> str:
    """Name the reason *text* is not a usable business description.

    Every verdict here requires the evidence to *characterise* the document,
    not merely to appear in it. Presence was the original test, and an audit of
    1,815 cached crawls showed what it cost: of the 14 junk verdicts read back
    against the live pages, 12 were real companies thrown out over a single
    line — a Wyndham hotel with a 1,910-word document rejected for one
    ``${ratingCount}``, a pharmacy rejected for "Sie haben kein Javascript
    aktiviert", an EMS studio chain rejected because one of its locations said
    "coming soon". See :data:`_MIN_JUNK_SHARE` for the measured thresholds.

    A ``repetitive`` verdict used to live here and was removed after measuring
    it: over 1,000 live sites it rejected 26 documents, every one of them a
    real business — a yacht harbour, a car dealership, three pharmacies, a
    hotel — with a median signal score of 768, and not one of them was caught
    by any other detector. Their unique-segment ratios clustered just under the
    threshold at 0.54, where genuine junk sits at 0.13-0.20. It was also
    redundant: :func:`signal_score` already counts a repeated segment once, so
    a page that says one thing forty times is scored as having said it once
    without the document having to be discarded.

    Args:
        text: Assembled document text.
        score: Result of :func:`signal_score`, recomputed when omitted. Only
            the ``parked`` and ``blocked`` verdicts consult it.

    Returns:
        One of ``hijacked``, ``parked``, ``blocked``, ``error_dump``,
        ``unrendered_template`` or ``consent_banner``; "" when the text looks
        like a real site.
    """
    lowered = text.lower()
    units = text_units(text)

    if len({m.group(1).lower() for m in _SPAM_RE.finditer(text)}) >= _MIN_SPAM_MARKERS:
        return "hijacked"

    for reason, markers, score_is_evidence in (
        ("parked", _PARKED_MARKERS, True),
        ("blocked", _BLOCKWALL_MARKERS, True),
        ("error_dump", _ERRORDUMP_MARKERS, False),
    ):
        if not any(marker in lowered for marker in markers):
            continue
        if marker_share(units, markers) < _MIN_JUNK_SHARE:
            continue
        # A page whose own title is the wall or the parking notice is the
        # wall, however long the explanation under it: an Anubis page scored
        # 189 on its proof-of-work essay. The companies the score guard
        # protects (the Wyndham hotel and the rest) all had real titles.
        if score_is_evidence and not _title_carries(units, markers):
            if score is None:
                score = signal_score(text)
            if score > _MAX_JUNK_SCORE:
                continue
        return reason

    if _PLACEHOLDER_RE.search(text) and _dominates(units, _PLACEHOLDER_RE.search):
        return "unrendered_template"

    if _is_consent_banner(text, lowered, units):
        return "consent_banner"

    return ""


def _title_carries(units: list[str], markers: tuple[str, ...]) -> bool:
    """Report whether the document's ``TITLE:`` unit carries any of *markers*.

    Args:
        units: Result of :func:`text_units`.
        markers: Lowercase marker phrases.

    Returns:
        True when the title unit contains a marker; False without a title.
    """
    title = next((unit for unit in units if unit.startswith("TITLE:")), "")
    lowered = title.lower()
    return any(marker in lowered for marker in markers)


def parked_by_redirect(final_url: str) -> bool:
    """Report whether the homepage ended on a domain marketplace.

    Args:
        final_url: Homepage URL after redirects.

    Returns:
        True when its host is, or is under, one of :data:`_PARKING_HOSTS`.
    """
    host = (urlparse(final_url or "").hostname or "").lower()
    return any(host == parking or host.endswith("." + parking)
               for parking in _PARKING_HOSTS)


def marker_share(units: list[str], markers: tuple[str, ...]) -> float:
    """Return the share of *units* carrying any of *markers*.

    Args:
        units: Result of :func:`text_units`.
        markers: Lowercase marker phrases.

    Returns:
        Ratio in ``[0, 1]``; 0.0 for an empty document, which nothing can
        dominate.
    """
    if not units:
        return 0.0
    hits = sum(
        1 for unit in units
        if any(marker in unit.lower() for marker in markers)
    )
    return hits / len(units)


def _dominates(units: list[str], matches: Callable[[str], object]) -> bool:
    """Report whether *matches* holds for a dominant share of *units*.

    Args:
        units: Result of :func:`text_units`.
        matches: Predicate applied to one unit; any truthy result counts.

    Returns:
        True when the matching share reaches :data:`_MIN_JUNK_SHARE`.
    """
    if not units:
        return False
    hits = sum(1 for unit in units if matches(unit))
    return hits / len(units) >= _MIN_JUNK_SHARE


def _is_consent_text(unit: str) -> bool:
    """Report whether one unit is consent-dialog vocabulary.

    Args:
        unit: One unit of the document.

    Returns:
        True when any consent marker appears in it.
    """
    lowered = unit.lower()
    return any(marker in lowered for marker in _CONSENT_MARKERS)


def _is_consent_banner(text: str, lowered: str, units: list[str]) -> bool:
    """Report whether a consent dialog stands in for the page's content.

    Three conditions, because two were not enough. A varied vocabulary and a
    dominant share together already stopped a thorough Impressum from being
    mistaken for a banner — a brewery and a bakery had been thrown out on three
    markers each, where the municipality whose banner *is* its homepage hits
    eight. What they did not stop is the case link discovery creates: when the
    homepage the crawler resolved is itself the privacy page, consent
    vocabulary genuinely dominates the document and the site is still a real
    company. Six were being deleted that way — a Telekom partner shop, an
    electrical contractor, a guesthouse, an orthopaedic practice, an oil mill
    and a sailing club — every one with the consent text confined to the single
    section that had swallowed the privacy page.

    So the third condition asks whether the banner is the *document* rather
    than one of its sections: drop the section carrying the most consent text
    and require the rest to still be consent text. Measured per heading-level
    unit over the cache:

        gemeinde-beispiel.example (banner is the page)   0.226 whole, 0.211 off-section
        telefonladen.example               0.191 whole, 0.138 off-section
        orthopaedie-praxis.example         0.320 whole, 0.000 off-section
        gaestehaus-musterau.example          0.245 whole, 0.000 off-section
        elektro-beispiel.example             0.144 whole, 0.093 off-section

    Note that the whole-document share does not separate those at all: the
    worst false positive scores higher on it than the true positive does. Only
    the off-section share does.

    Args:
        text: Assembled document text.
        lowered: The same text lowercased, computed once by the caller.
        units: Result of :func:`text_units`, computed once by the caller.

    Returns:
        True when the document is a consent dialog rather than a business.
    """
    distinct = sum(1 for marker in _CONSENT_MARKERS if marker in lowered)
    if distinct < _MIN_CONSENT_MARKERS:
        return False
    if not _dominates(units, _is_consent_text):
        return False

    elsewhere = _outside_worst_section(text)
    if not elsewhere:
        # One section, and it is the banner: the banner is the whole document.
        return True
    return _dominates(elsewhere, _is_consent_text)


def _outside_worst_section(text: str) -> list[str]:
    """Return the units of every section but the most consent-heavy one.

    :func:`render_text` emits exactly one line per section, so a line *is* a
    section and no label vocabulary is needed here — which also means this
    keeps working on documents written by an older renderer that emitted
    sections the current one does not.

    Args:
        text: Assembled document text.

    Returns:
        Units of the remaining sections; empty when there is only one section.
    """
    sections = [text_units(line) for line in text.splitlines() if line.strip()]
    if len(sections) < 2:
        return []
    worst = max(
        range(len(sections)),
        key=lambda index: sum(1 for u in sections[index] if _is_consent_text(u)),
    )
    return [
        unit
        for index, section in enumerate(sections)
        if index != worst
        for unit in section
    ]


def judge_status(text: str, score: int, config: ExtractConfig) -> str:
    """Decide the document's status from its content.

    Junk is checked before the size threshold on purpose: length is exactly how
    junk presents itself here, so testing the threshold first would admit the
    worst pages carrying the highest scores.

    Args:
        text: Assembled document text.
        score: Result of :func:`signal_score`.
        config: Thresholds.

    Returns:
        ``ok``, ``junk`` or ``empty``.
    """
    if not text.strip():
        return STATUS_EMPTY
    reason = detect_junk(text, score)
    if reason:
        logger.debug(f"Document rejected as junk ({reason})")
        return STATUS_JUNK
    return STATUS_OK if score >= config.signal_threshold_words else STATUS_EMPTY


# Keywords the useful Impressum facts cluster around: legal form, activity,
# register entries and the address block.
_IMPRESSUM_ANCHOR_RE = re.compile(
    r"gesch[äa]ftsf[üu]hr|inhaber|vertretungsberechtigt|vertreten\s+durch|vorstand"
    r"|\bceo\b|firma|rechtsform|t[äa]tigkeit|gegenstand|handelsregister|hrb\b|hra\b"
    r"|registergericht|ust|steuernummer|\b\d{5}\s+[A-ZÄÖÜ]",
    re.IGNORECASE,
)
_ANCHOR_WINDOW = 400
# The provider line ("Angaben gemäß § 5 TMG" then the company name) opens the
# page ahead of every keyword, so the head is always kept.
_HEAD_WINDOW = 600


def condense_impressum(text: str, max_chars: int = 2_000) -> str:
    """Cut an Impressum page down to the windows that carry facts.

    German Impressum pages are mostly privacy boilerplate; the legal form,
    managing director and register number cluster around a handful of keywords.
    Keeping ±400 characters around each, merged where they overlap, drops the
    boilerplate without losing the fields.

    Args:
        text: Full plain text of the Impressum page.
        max_chars: Hard cap on the result.

    Returns:
        Condensed text, at most *max_chars* characters. Short pages and pages
        with no recognisable anchor are simply truncated — there is nothing to
        select in either case.
    """
    if not text:
        return ""
    if len(text) <= _HEAD_WINDOW + _ANCHOR_WINDOW:
        return text[:max_chars]

    spans: list[list[int]] = []
    for match in _IMPRESSUM_ANCHOR_RE.finditer(text):
        start = max(0, match.start() - _ANCHOR_WINDOW)
        end = min(len(text), match.end() + _ANCHOR_WINDOW)
        if spans and start <= spans[-1][1]:
            spans[-1][1] = max(spans[-1][1], end)
        else:
            spans.append([start, end])

    if not spans:
        return text[:max_chars]

    if spans[0][0] > 0:
        head_end = min(len(text), _HEAD_WINDOW)
        if head_end >= spans[0][0]:
            spans[0][0] = 0
        else:
            spans.insert(0, [0, head_end])

    return " […] ".join(text[start:end] for start, end in spans)[:max_chars]
