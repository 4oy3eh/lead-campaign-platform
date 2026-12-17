#!/usr/bin/env python3
"""EmailFinder — stateless helper that finds a contact email for a company website.

Pipeline (no AI required):
  1. Fetch homepage HTML → regex search for email addresses
  2. If none found → AI call through the LLM client (contact_suggest_pages.txt)
     → get contact-page candidates
  3. Fetch each candidate page → regex search for email addresses
  4. Validate: email domain must loosely match the company website domain
  5. Return normalised result dict

No AI entry is strictly required — the finder degrades gracefully to homepage-only
search when the LLM client has none. "No AI entry can answer now" and Stop
propagate (``no_answer_now``) instead of being recorded as "not found".
"""
from __future__ import annotations

import logging
import re
from collections.abc import Callable
from typing import Optional
from urllib.parse import urlparse

from shared.http_fetcher import fetch_raw_html
from shared.llm.errors import no_answer_now
from shared.llm.gate import Gate
from shared.llm.pii import MARGIN, Policy, restore_exact
from shared.llm.retry import LLMEvent
from shared.org_key import same_site

logger = logging.getLogger(__name__)

# Regex that matches most real-world email addresses
_EMAIL_RE = re.compile(
    r"[a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,}",
    re.IGNORECASE,
)

# Noise addresses we never want to store
_BLACKLIST_PATTERNS = re.compile(
    r"(example|noreply|no-reply|donotreply|do-not-reply|@sentry\.|@example\.|"
    r"@test\.|\.png@|\.jpg@|\.gif@|woff@)",
    re.IGNORECASE,
)

_MAX_HTML_CHARS = 100_000
_SUGGEST_PROMPT = "prompts/contact_suggest_pages.txt"

# Obfuscation patterns: expand "name(at)domain(dot)com" → "name@domain.com"
_OBFUSCATION_PATTERNS: list[tuple[re.Pattern, str]] = [
    # name(at)domain(dot)com
    (re.compile(r"([a-zA-Z0-9._%+\-]+)\s*\(at\)\s*([a-zA-Z0-9.\-]+)\s*\(dot\)\s*([a-zA-Z]{2,})", re.IGNORECASE), r"\1@\2.\3"),
    # name [at] domain [dot] com
    (re.compile(r"([a-zA-Z0-9._%+\-]+)\s*\[at\]\s*([a-zA-Z0-9.\-]+)\s*\[dot\]\s*([a-zA-Z]{2,})", re.IGNORECASE), r"\1@\2.\3"),
    # name AT domain DOT com  (also lowercase via IGNORECASE)
    (re.compile(r"([a-zA-Z0-9._%+\-]+)\s+AT\s+([a-zA-Z0-9.\-]+)\s+DOT\s+([a-zA-Z]{2,})", re.IGNORECASE), r"\1@\2.\3"),
    # name_at_domain_dot_com
    (re.compile(r"([a-zA-Z0-9._%+\-]+)_at_([a-zA-Z0-9.\-]+)_dot_([a-zA-Z]{2,})", re.IGNORECASE), r"\1@\2.\3"),
]


def _deobfuscate(text: str) -> str:
    """Expand common email obfuscation patterns to plain email@domain.tld form.

    Args:
        text: Raw HTML or plain text that may contain obfuscated email addresses.

    Returns:
        Text with obfuscated patterns replaced by standard email format.
    """
    for pattern, replacement in _OBFUSCATION_PATTERNS:
        text = pattern.sub(replacement, text)
    return text


class EmailFinder:
    """Find a contact email address from a company website.

    Optionally asks the AI for the contact page when no email is on the
    homepage. Without an AI entry the search is limited to the homepage.

    Attributes:
        on_status: Optional callable(str) — receives status messages for UI display.
    """

    def __init__(self, llm: object = None, gate: Gate | None = None,
                 on_event: Callable[[LLMEvent], None] | None = None) -> None:
        """Initialise the finder.

        Args:
            llm: The process-wide ``shared.llm.client.LLMClient``; None or a
                client without entries means homepage-only mode.
            gate: Stop of the run, for the client's waits.
            on_event: Gets the client's failovers and waits.
        """
        self._llm = llm if llm is not None and llm.entries.entries else None
        self._gate = gate
        self._on_event = on_event
        self.on_status: Optional[Callable[[str], None]] = None

    # =========================================================================
    # PUBLIC API
    # =========================================================================

    def find(self, website: str, firm: str = "") -> dict:
        """Find a contact email for a company website.

        Args:
            website: Company website URL (with or without scheme).
            firm: The firm's own name as the database holds it: never
                removed as a person by the privacy filter.

        Returns:
            Dict with keys:
                email       (str | None)
                source_url  (str | None)  — page where email was found
                error       (str | None)
        """
        if not website.startswith(("http://", "https://")):
            website = "https://" + website

        domain = _extract_domain(website)

        # 1. Fetch homepage
        html = fetch_raw_html(website)
        if not html:
            return self._result(error="Homepage unreachable")

        # 2. Regex on homepage
        email = self._best_email(html, domain)
        if email:
            logger.info(f"Email found on homepage: {email}")
            return self._result(email=email, source_url=website)

        # 3. AI: find contact page candidates
        candidates = self._find_contact_urls(html, website, firm)
        logger.info(f"Email finder contact-page candidates for {website}: {candidates}")

        # 4. Try each candidate
        for url in candidates:
            if self.on_status:
                self.on_status(f"  Checking {url}")
            page_html = fetch_raw_html(url)
            if not page_html:
                continue
            email = self._best_email(page_html, domain)
            if email:
                logger.info(f"Email found at {url}: {email}")
                return self._result(email=email, source_url=url)

        return self._result()

    # =========================================================================
    # PRIVATE — AI
    # =========================================================================

    def _find_contact_urls(self, html: str, base_url: str, firm: str = "") -> list[str]:
        """Ask the AI for contact-page candidates.

        Returns an empty list without an AI entry or when the call fails for
        this site; "no AI entry can answer now" and Stop propagate.

        Args:
            html: Homepage HTML.
            base_url: Homepage URL.
            firm: The firm's own name as the database holds it: never
                removed as a person by the privacy filter.

        Returns:
            List of up to 1 absolute contact-page URL on the firm's own site.
        """
        if self._llm is None:
            return []
        try:
            # The page goes through the privacy filter as HTML; the URL does not.
            result = self._llm.generate(
                _SUGGEST_PROMPT, {"html": html[:_MAX_HTML_CHARS + MARGIN]},
                task="enrichment", pii=Policy.FULL_HTML, keep=[firm], fixed={"base_url": base_url},
                limit=_MAX_HTML_CHARS, gate=self._gate, on_event=self._on_event)
            raw = restore_exact(result.text, result.placeholders)
            data = _parse_json(raw)
            if not data or not isinstance(data, dict):
                return []
            urls = data.get("suggested_urls", [])
            first = [u for u in urls if isinstance(u, str) and u.startswith("http")][:1]
            # An address on a stranger's page would be stored as the firm's.
            own = [url for url in first if same_site(url, base_url)]
            if first and not own:
                logger.warning(f"Contact page {first[0]} is not on the site of {base_url}, "
                               f"not fetched")
            return own
        except Exception as exc:
            if no_answer_now(exc):
                raise
            logger.error(f"_find_contact_urls failed for {base_url}: {exc}")
            return []

    # =========================================================================
    # PRIVATE — EMAIL EXTRACTION
    # =========================================================================

    def _best_email(self, html: str, domain: str) -> str | None:
        """Extract the best matching email from HTML.

        Preference:
          1. Addresses whose domain matches the company domain (first match)
          2. Any non-blacklisted address (first match)

        Args:
            html: Raw HTML or text to search.
            domain: Company website domain for preference matching.

        Returns:
            Best email address found, or None.
        """
        candidates = _EMAIL_RE.findall(_deobfuscate(html))
        # Deduplicate while preserving order
        seen: set[str] = set()
        unique: list[str] = []
        for addr in candidates:
            low = addr.lower()
            if low not in seen:
                seen.add(low)
                unique.append(addr)

        # Filter blacklisted
        clean = [a for a in unique if not _BLACKLIST_PATTERNS.search(a)]
        if not clean:
            return None

        # Prefer same domain
        for addr in clean:
            addr_domain = addr.split("@", 1)[1].lower()
            if domain and (addr_domain == domain or addr_domain.endswith("." + domain)):
                return addr.lower()

        return clean[0].lower()

    # =========================================================================
    # PRIVATE — HELPERS
    # =========================================================================

    def _result(
        self,
        email: str | None = None,
        source_url: str | None = None,
        error: str | None = None,
    ) -> dict:
        """Build a normalised result dict.

        Args:
            email: Found email address (lowercase), or None.
            source_url: URL where email was found.
            error: Error message on failure.

        Returns:
            Normalised result dict.
        """
        return {"email": email, "source_url": source_url, "error": error}


# =============================================================================
# Module-level helpers
# =============================================================================

def _extract_domain(url: str) -> str:
    """Return the registered domain from a URL (strips www prefix).

    Args:
        url: Absolute URL string.

    Returns:
        Domain string, e.g. 'example.de'.  Empty string on failure.
    """
    try:
        hostname = urlparse(url).hostname or ""
        if hostname.startswith("www."):
            hostname = hostname[4:]
        return hostname.lower()
    except Exception:
        return ""


def _parse_json(text: str) -> dict | None:
    """Parse a JSON object from raw text, stripping markdown fences.

    Args:
        text: Raw text potentially containing a JSON object.

    Returns:
        Parsed dict, or None on failure.
    """
    import json

    if not text:
        return None
    cleaned = text.strip()
    if "```" in cleaned:
        parts = cleaned.split("```")
        if len(parts) >= 3:
            cleaned = parts[1]
            if cleaned.startswith("json"):
                cleaned = cleaned[4:]
            cleaned = cleaned.strip()
    cleaned = cleaned.strip("`").strip()
    if not cleaned.startswith("{"):
        start = cleaned.find("{")
        end = cleaned.rfind("}")
        if start != -1 and end != -1:
            cleaned = cleaned[start : end + 1]
    try:
        return json.loads(cleaned)
    except json.JSONDecodeError:
        return None
