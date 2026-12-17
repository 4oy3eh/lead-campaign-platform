#!/usr/bin/env python3
"""Distil scraped HTML/text to the minimal context the Gemini prompts need.

Pure functions (no Qt, no DB, no network — only ``re`` / ``bs4`` / ``urllib``),
shared by the interactive (:mod:`workers.unified_enrichment_worker`) and night
batch (:mod:`workers.batch_enrichment_worker`) enrichers. Previously these
lived as static methods on the ``UnifiedEnrichmentWorker`` QThread, which the
batch worker reached into; moved here so both depend on a plain module.
"""
from __future__ import annotations

import re

# Links worth showing to Gemini in the all-links dump: anything that could
# be an impressum/legal or contact(-form) page. Intentionally wider than
# the heuristic regexes in find_links_heuristic so Gemini keeps an edge
# on unusual labels, while product/blog body links are dropped entirely.
_LINK_KEEP_RE = re.compile(
    r"impressum|imprint|legal|rechtlich|anbieter|pflicht|kontakt|contact"
    r"|anfrage|formular|schreib|feedback|nachricht|reach|touch|datenschutz|agb",
    re.IGNORECASE,
)
_MAX_STRUCT_LINKS = 60
_MAX_BODY_LINKS = 40

# Anchors around which the relevant impressum data clusters. Used by
# condense_impressum_text to cut long pages down to the useful windows.
_IMPRESSUM_ANCHOR_RE = re.compile(
    r"geschäftsführ|inhaber|vertretungsberechtigt|vertreten\s+durch|vorstand"
    r"|\bceo\b|kontakt|e-?mail|@|\(at\)|\[at\]|\bat\b\s*\w+\s*\b(dot|punkt)\b"
    r"|telefon|ust|hrb|registergericht|\b\d{4,5}\s+[A-ZÄÖÜ]",
    re.IGNORECASE,
)
_ANCHOR_WINDOW = 400  # chars kept on each side of an anchor match
# Head of the page, always kept: the Diensteanbieter line with the company
# name sits there, ahead of any anchor keyword.
_HEAD_WINDOW = 600


def extract_js_links(raw_html: str, soup=None) -> list[tuple[str, str, str]]:
    """Extract links hidden in JS and infer missing ones from navigation text.

    Handles three patterns common on page-builder sites (Divi etc.):
    1. ``var et_link_options_data = [{"class":"...","url":"..."}]`` arrays.
    2. ``window.open("url", ...)`` calls anywhere in inline scripts.
    3. Keyword fallback: if legal/contact words appear in header/nav/footer
       text but no matching ``<a href>`` exists, synthetic inferred links are
       generated so Gemini can still resolve them.

    Args:
        raw_html: Full raw page HTML (used for regex over script blocks).
        soup: Optional BeautifulSoup of the structural blocks (header/nav/footer).
            Used for Divi class→label lookup and keyword fallback nav text.
            When None, Divi labels fall back to URL and keyword fallback is skipped.

    Returns:
        List of ``(href, label, source)`` tuples where *source* is ``"js"``
        for real links extracted from JS and ``"inferred"`` for keyword-based
        guesses. Not yet deduplicated.
    """
    import json
    import re

    result: list[tuple[str, str, str]] = []

    # ------------------------------------------------------------------
    # 1. Divi et_link_options_data
    # ------------------------------------------------------------------
    et_match = re.search(
        r"var\s+et_link_options_data\s*=\s*(\[[\s\S]*?\])\s*;",
        raw_html,
    )
    if et_match:
        try:
            entries = json.loads(et_match.group(1))
        except Exception:
            entries = []
            for m in re.finditer(r"\{[^{}]+\}", et_match.group(1)):
                try:
                    entries.append(json.loads(m.group(0)))
                except Exception:
                    pass
        for entry in entries:
            url = (entry.get("url") or "").strip()
            if not url or url.startswith(("mailto:", "tel:", "#")):
                continue
            css_class = (entry.get("class") or "").strip()
            label = url
            if css_class and soup is not None:
                el = soup.find(class_=css_class)
                if el:
                    label = el.get_text(strip=True)[:80] or url
            result.append((url, label, "js"))

    # ------------------------------------------------------------------
    # 2. window.open() calls
    # ------------------------------------------------------------------
    for m in re.finditer(
        r'window\.open\s*\(\s*["\']([^"\'#][^"\']*)["\']',
        raw_html,
    ):
        url = m.group(1).strip()
        if url and not url.startswith(("mailto:", "tel:")):
            result.append((url, url, "js"))

    # ------------------------------------------------------------------
    # 3. Keyword fallback: infer legal/contact URLs from nav text
    # ------------------------------------------------------------------
    if soup is None:
        return result

    INFER_MAP = [
        ("impressum",    "/impressum"),
        ("imprint",      "/impressum"),
        ("legal notice", "/legal-notice"),
        ("legal",        "/legal"),
        ("kontakt",      "/kontakt"),
        ("contact",      "/contact"),
        ("datenschutz",  "/datenschutz"),
        ("agb",          "/agb"),
        ("privacy",      "/privacy"),
    ]
    nav_text = " ".join(
        block.get_text(separator=" ", strip=True).lower()
        for selector in ("header", "nav", "footer")
        for block in soup.find_all(selector)
    )
    existing_hrefs_lower = {
        a["href"].strip().lower().rstrip("/")
        for a in soup.find_all("a", href=True)
    }
    existing_hrefs_lower.update(
        href.lower().rstrip("/") for href, _, _src in result
    )
    for keyword, inferred in INFER_MAP:
        if keyword in nav_text and inferred.lower() not in existing_hrefs_lower:
            result.append((inferred, f"{keyword} (inferred)", "inferred"))
            existing_hrefs_lower.add(inferred.lower())

    return result


def extract_homepage_essentials(raw_html: str, include_links: bool = True) -> str:
    """Distil homepage HTML to the parts needed for link/industry extraction.

    Approach:
    - Structural blocks (header/nav/footer) are regex-extracted from the
      **full** raw HTML so the footer is always present, even on 500 KB pages
      where it would be cut off by a naive truncation before parsing.
    - A separate main soup is built from the first 200 KB only for title,
      meta description, headings, and body text.
    - Media tags, gallery widgets, and Elementor/Divi attribute noise are
      stripped aggressively to keep the prompt well under 25 KB.
    - Links are rendered as minimal ``<a href>text</a>`` anchors; body links
      are kept only when they look like legal/contact candidates.

    Args:
        raw_html: Full untruncated HTML of the homepage.
        include_links: When False (heuristic already resolved impressum and
            contact URLs) the structural blocks and the link dump are
            omitted — only industry signals (title, meta, headings, body
            text) are returned, cutting the prompt to a fraction.

    Returns:
        Compact HTML string safe to pass directly into the Gemini prompt.
    """
    import re
    from bs4 import BeautifulSoup

    _JUNK_TAGS = [
        "script", "style", "svg", "noscript", "iframe", "template",
        "img", "picture", "video", "source", "audio",
        "figure", "figcaption", "canvas",
    ]
    _JUNK_ATTRS = frozenset({
        "data-elementor-settings", "data-settings", "data-e-type",
        "data-element_type", "data-id", "data-widget_type",
        "data-et-multi-view", "data-lazy-src", "data-lazy-srcset",
        "data-lazy-sizes", "srcset", "sizes", "data-thumbnail",
        "data-width", "data-height", "style",
        # Presentation-only attributes — pure token noise for Gemini.
        "class", "id", "target", "rel", "tabindex", "role",
    })
    _GALLERY_CLASSES = frozenset({
        "gallery", "carousel", "slider", "swiper",
        "logo-carousel", "image-carousel",
    })

    def _clean(s) -> None:
        """Decompose junk tags/elements and strip noisy attributes in-place."""
        for tag in s(_JUNK_TAGS):
            tag.decompose()
        to_remove = [
            el for el in s.find_all(True)
            if any(
                any(gc in c for gc in _GALLERY_CLASSES)
                for c in (el.get("class") or [])
            )
        ]
        for el in to_remove:
            el.decompose()
        for el in s.find_all(True):
            for attr in _JUNK_ATTRS:
                el.attrs.pop(attr, None)

    try:
        struct_soup = None
        js_links: list[tuple[str, str, str]] = []

        if include_links:
            # --------------------------------------------------------------
            # Step 1: Regex-extract structural blocks from the FULL raw HTML.
            # This guarantees footer/nav/header are always present regardless
            # of page size — a soup built from raw_html[:N] would miss a
            # footer that starts at byte N+1.
            # --------------------------------------------------------------
            struct_parts: list[str] = []
            for tag in ("header", "nav", "footer"):
                for m in re.finditer(
                    rf"<{tag}[\s>][\s\S]*?</{tag}>",
                    raw_html,
                    re.IGNORECASE,
                ):
                    struct_parts.append(m.group(0))
            structural_html = "\n".join(struct_parts)

            # --------------------------------------------------------------
            # Step 2: Build structural mini-soup (untruncated, small fragment).
            # Used for Divi class lookup and keyword fallback nav text in
            # extract_js_links, then cleaned for link harvest.
            # --------------------------------------------------------------
            struct_soup = (
                BeautifulSoup(structural_html, "html.parser")
                if structural_html else None
            )

            # --------------------------------------------------------------
            # Step 3: Extract JS-hidden links from full raw HTML.
            # struct_soup provides Divi class→label lookup and keyword fallback.
            # --------------------------------------------------------------
            js_links = extract_js_links(raw_html, struct_soup)

            # Clean structural soup AFTER extract_js_links (needs live soup)
            if struct_soup is not None:
                _clean(struct_soup)

        # ------------------------------------------------------------------
        # Step 4: Main soup from truncated HTML — only for title/meta/headings
        # and body text. Structural content already extracted above.
        # ------------------------------------------------------------------
        main_soup = BeautifulSoup(raw_html[:200_000], "html.parser")
        _clean(main_soup)

        parts: list[str] = []

        # title
        title = main_soup.find("title")
        if title:
            parts.append(str(title))

        # meta description
        meta = main_soup.find("meta", attrs={"name": "description"})
        if meta:
            parts.append(str(meta))

        # ------------------------------------------------------------------
        # Step 5: Collect <a> tags (deduped) + JS-discovered links, rendered
        # as minimal anchors. Structural links are kept wholesale (bounded,
        # most likely to contain Impressum/Kontakt); body links only when
        # they look like legal/contact candidates — product/blog links are
        # pure token noise for this prompt.
        # ------------------------------------------------------------------
        if include_links:
            keep_re = _LINK_KEEP_RE
            seen_hrefs: set[str] = set()
            link_parts: list[str] = []

            def _anchor(href: str, text: str, source: str = "") -> str:
                src = f' data-source="{source}"' if source else ""
                return f'<a href="{href}"{src}>{text[:80]}</a>'

            if struct_soup is not None:
                for a in struct_soup.find_all("a", href=True):
                    href = a["href"].strip()
                    if href and href not in seen_hrefs:
                        seen_hrefs.add(href)
                        link_parts.append(_anchor(href, a.get_text(strip=True)))
                    if len(link_parts) >= _MAX_STRUCT_LINKS:
                        break

            body_kept = 0
            for a in main_soup.find_all("a", href=True):
                href = a["href"].strip()
                text = a.get_text(strip=True)
                if (
                    href
                    and href not in seen_hrefs
                    and keep_re.search(href + " " + text)
                ):
                    seen_hrefs.add(href)
                    link_parts.append(_anchor(href, text))
                    body_kept += 1
                    if body_kept >= _MAX_BODY_LINKS:
                        break

            for href, label, source in js_links:
                if href not in seen_hrefs:
                    seen_hrefs.add(href)
                    link_parts.append(_anchor(href, label, source))

            if link_parts:
                parts.append(
                    "<div id='all-links'>" + "".join(link_parts) + "</div>"
                )

        # headings for industry classification
        for tag in main_soup.find_all(["h1", "h2", "h3"]):
            parts.append(str(tag))

        # short body text excerpt (strip structural chrome first)
        for tag in main_soup(["nav", "header", "footer", "aside"]):
            tag.decompose()
        body_text = " ".join(main_soup.get_text(separator=" ", strip=True).split())
        parts.append(f"<div id='body-text'>{body_text[:3_000]}</div>")

        cap = 25_000 if include_links else 8_000
        return "\n".join(parts)[:cap]

    except Exception:
        clean = re.sub(r"<script[\s\S]*?</script>", "", raw_html, flags=re.IGNORECASE)
        clean = re.sub(r"<style[\s\S]*?</style>", "", clean, flags=re.IGNORECASE)
        return clean[:25_000]


def condense_impressum_text(text: str, max_chars: int = 10_000) -> str:
    """Reduce impressum text to windows around data-bearing anchors.

    CEO, email, and address lines cluster around a handful of keywords
    (Geschäftsführer, E-Mail, HRB, PLZ+city …). Long impressum pages —
    often bloated with privacy boilerplate — are cut to ±400-char windows
    around those anchors, merged when overlapping. Typically saves 50–70 %
    of the tokens on this prompt with no information loss.

    Falls back to plain truncation when no anchors are found (nothing to
    extract anyway — Gemini will return found=false) or when the text is
    already short.

    Args:
        text: Full plain text of the impressum page.
        max_chars: Hard cap applied to the condensed result.

    Returns:
        Condensed text, at most *max_chars* characters.
    """
    if len(text) <= 4_000:
        return text[:max_chars]

    spans: list[list[int]] = []
    for m in _IMPRESSUM_ANCHOR_RE.finditer(text):
        start = max(0, m.start() - _ANCHOR_WINDOW)
        end = min(len(text), m.end() + _ANCHOR_WINDOW)
        if spans and start <= spans[-1][1]:
            spans[-1][1] = max(spans[-1][1], end)
        else:
            spans.append([start, end])

    if not spans:
        # No anchors means nothing to extract; plain truncation, as before.
        return text[:max_chars]

    # The provider line ("Angaben gemäß § 5 TMG" → company name → address)
    # opens the page, usually ahead of every anchor keyword. Without keeping
    # the head, the company name is exactly the field that gets cut away and
    # the model never sees the value it is asked for. Merged into the first
    # span when they overlap, so nothing is duplicated.
    if spans[0][0] > 0:
        head_end = min(len(text), _HEAD_WINDOW)
        if head_end >= spans[0][0]:
            spans[0][0] = 0
        else:
            spans.insert(0, [0, head_end])

    condensed = " […] ".join(text[s:e] for s, e in spans)
    return condensed[:max_chars]


def extract_form_essentials(raw_html: str) -> str:
    """Extract form-relevant markup from HTML to minimise token usage.

    Contact forms are NOT always wrapped in <form> tags. Modern stacks use:
    - HubSpot/Pardot: <div class="hbspt-form"> rendered by JS
    - React/Vue: <input>/<textarea> inside <div> wrappers, submit via fetch()
    - Typeform/Calendly: <iframe> pointing to an external form service
    - Multi-step wizards: plain <div> steps, no <form> wrapper at all

    Strategy (in priority order):
    1. <form> tags — traditional forms, most reliable
    2. Containers with <input>/<textarea>/<select> outside any <form>
       (collect the closest named/id'd ancestor, up to 3 levels up)
    3. <iframe> tags whose src suggests a form service
    4. Fallback: stripped plain text so Gemini can return found=false cleanly

    Returns:
        Compact HTML string with all form-like markup (max ~15 KB).
    """
    _FORM_SERVICES = (
        "hubspot", "pardot", "salesforce", "typeform", "tally",
        "mailchimp", "activecamp", "calendly", "pipedrive",
        "zoho", "freshdesk", "zendesk", "wufoo", "jotform",
    )

    try:
        from bs4 import BeautifulSoup

        soup = BeautifulSoup(raw_html[:300_000], "html.parser")
        for tag in soup(["script", "style", "noscript", "svg", "img", "video"]):
            tag.decompose()

        parts: list[str] = []
        seen_ids: set[int] = set()

        def _add(el) -> None:
            eid = id(el)
            if eid not in seen_ids:
                seen_ids.add(eid)
                parts.append(str(el))

        # 1. Traditional <form> tags
        for form in soup.find_all("form"):
            _add(form)

        # 2. Interactive fields outside any <form>
        for field in soup.find_all(["input", "textarea", "select"]):
            if field.find_parent("form"):
                continue
            # Walk up to find a meaningful container (has id/class, not body/html)
            container = field.parent
            for _ in range(3):
                if container is None or container.name in ("body", "html", "[document]"):
                    break
                if container.get("id") or container.get("class"):
                    break
                container = container.parent
            if container and container.name not in ("body", "html", "[document]", None):
                _add(container)
            else:
                _add(field)

        # 3. iframes pointing to known form services
        for iframe in soup.find_all("iframe"):
            src = (iframe.get("src") or "").lower()
            if any(svc in src for svc in _FORM_SERVICES):
                parts.append(f'<iframe src="{iframe.get("src")}" '
                             f'title="{iframe.get("title", "")}"></iframe>')

        if parts:
            return "\n".join(parts)[:15_000]

        # 4. Fallback: stripped text (Gemini returns found=false cleanly)
        text = " ".join(soup.get_text(separator=" ", strip=True).split())
        return text[:8_000]

    except Exception:
        return raw_html[:15_000]


def find_links_heuristic(
    raw_html: str,
    base_url: str,
) -> tuple[str | None, str | None]:
    """Try to find impressum and contact-form URLs without a Gemini call.

    Uses all link extraction strategies already present in the worker:
    - Standard <a href> tags (header/nav/footer first, then body)
    - JS-hidden links via extract_js_links (Divi, window.open, inferred)

    Matching is intentionally broad: checks both href path and visible link
    text so that labels like "Rechtliches" or "Schreib uns" are caught.

    Args:
        raw_html: Full raw homepage HTML.
        base_url: Homepage URL used to resolve relative hrefs.

    Returns:
        Tuple (impressum_url, contact_url). Either may be None when not found.
    """
    import re
    from urllib.parse import urljoin, urlparse
    from bs4 import BeautifulSoup

    _IMPRESSUM = re.compile(
        r"impressum|imprint|legal.?notice|pflichtangaben|rechtliche.?hinweise",
        re.IGNORECASE,
    )
    _CONTACT = re.compile(
        r"kontakt|contact|anfrage|schreib|formular|feedback|nachricht|reach.?us",
        re.IGNORECASE,
    )

    base_domain = urlparse(base_url).netloc

    def _resolve(href: str) -> str | None:
        if not href or href.startswith(("mailto:", "tel:", "javascript:", "#")):
            return None
        full = urljoin(base_url, href)
        # Accept same-domain URLs and inferred relative paths (/impressum etc.)
        parsed = urlparse(full)
        if parsed.netloc and parsed.netloc != base_domain:
            return None
        return full

    impressum_url: str | None = None
    contact_url: str | None = None

    try:
        # Build structural soup (header/nav/footer) from full HTML via regex —
        # mirrors the approach in extract_homepage_essentials so footer links
        # on large pages are never missed.
        struct_parts: list[str] = []
        for tag in ("header", "nav", "footer"):
            for m in re.finditer(
                rf"<{tag}[\s>][\s\S]*?</{tag}>", raw_html, re.IGNORECASE
            ):
                struct_parts.append(m.group(0))
        struct_html = "\n".join(struct_parts)
        struct_soup = BeautifulSoup(struct_html, "html.parser") if struct_html else None

        main_soup = BeautifulSoup(raw_html[:200_000], "html.parser")

        # Collect <a> tags: structural first (higher priority), then body
        all_anchors: list[tuple[str, str]] = []  # (href, text)
        for soup in filter(None, [struct_soup, main_soup]):
            for a in soup.find_all("a", href=True):
                all_anchors.append((a["href"].strip(), a.get_text(strip=True)))

        # Also include JS-discovered links
        for href, label, _src in extract_js_links(raw_html, struct_soup):
            all_anchors.append((href, label))

        for href, text in all_anchors:
            url = _resolve(href)
            if url is None:
                continue
            combined = href + " " + text
            if impressum_url is None and _IMPRESSUM.search(combined):
                impressum_url = url
            if contact_url is None and _CONTACT.search(combined):
                contact_url = url
            if impressum_url and contact_url:
                break

    except Exception:
        pass

    return impressum_url, contact_url
