#!/usr/bin/env python3
"""CeoFinder — stateless helper that finds a CEO/owner from a company website.

Pipeline (2 AI calls max per company, through the LLM client):
  1. Fetch homepage HTML
  2. AI call #1 (ceo_page_finder): find /team /about /management page URL
  3. Fetch the found page (plain text via BeautifulSoup)
  4. AI call #2 (ceo_from_page): extract CEO name, title, gender, confidence
  5. Return normalised result dict

"No AI entry can answer now" and Stop propagate (``no_answer_now``): they say
nothing about the company, so they are not recorded as "not found".
"""
from __future__ import annotations

import json
import logging
from collections.abc import Callable
from typing import Optional

from bs4 import BeautifulSoup

from shared.http_fetcher import fetch_raw_html
from shared.llm.errors import no_answer_now
from shared.llm.gate import Gate
from shared.llm.pii import MARGIN, Policy, restore_exact
from shared.llm.retry import LLMEvent
from shared.org_key import same_site

logger = logging.getLogger(__name__)

_MAX_HTML_CHARS = 80_000
_MAX_TEXT_CHARS = 8_000
_PAGE_FINDER_PROMPT = "prompts/ceo_page_finder.txt"
_CEO_EXTRACT_PROMPT = "prompts/ceo_from_page.txt"


class CeoFinder:
    """Find CEO/Geschäftsführer from a company website via two AI calls.

    Attributes:
        on_status: Optional callable(str) — receives status messages for UI display.
    """

    def __init__(self, llm: object, gate: Gate | None = None,
                 on_event: Callable[[LLMEvent], None] | None = None) -> None:
        """Initialise the finder.

        Args:
            llm: The process-wide ``shared.llm.client.LLMClient``.
            gate: Stop of the run, for the client's waits.
            on_event: Gets the client's failovers and waits.
        """
        self._llm = llm
        self._gate = gate
        self._on_event = on_event
        self.on_status: Optional[Callable[[str], None]] = None

    # =========================================================================
    # PUBLIC API
    # =========================================================================

    def find(self, website: str, firm: str = "") -> dict:
        """Find CEO from a company website.

        Args:
            website: Company website URL (with or without scheme).
            firm: The firm's own name as the database holds it: never
                removed as a person by the privacy filter.

        Returns:
            Dict with keys:
                ceo_name    (str | None)
                ceo_title   (str | None)
                ceo_gender  ('Herr' | 'Frau' | None)
                found       (bool)
                confidence  (float)
                source_url  (str | None)  — page where CEO was found
                error       (str | None)
        """
        if not website.startswith(("http://", "https://")):
            website = "https://" + website

        # 1. Fetch homepage
        html = fetch_raw_html(website)
        if not html:
            return self._result(found=False, error="Homepage unreachable")

        # 2. Find team/about page URL
        candidate_urls = self._find_team_page(html, website, firm)
        logger.info(f"CEO finder candidates for {website}: {candidate_urls}")

        # 3+4. Try each candidate, return first success
        for url in candidate_urls:
            if self.on_status:
                self.on_status(f"  Fetching {url}")
            page_html = fetch_raw_html(url)
            if not page_html:
                continue
            page_text = self._html_to_text(page_html)
            result = self._extract_ceo(page_text, url, firm)
            if result.get("found") and result.get("confidence", 0) > 0:
                result["source_url"] = url
                return result

        # 5. Fallback: try extracting directly from homepage text
        homepage_text = self._html_to_text(html)
        result = self._extract_ceo(homepage_text, website, firm)
        result["source_url"] = website if result.get("found") else None
        return result

    # =========================================================================
    # PRIVATE — AI CALLS
    # =========================================================================

    def _find_team_page(self, html: str, base_url: str, firm: str = "") -> list[str]:
        """AI call #1: find team/about/management page URL.

        Args:
            html: Homepage HTML.
            base_url: Homepage URL for absolute-URL resolution.
            firm: The firm's own name as the database holds it: never
                removed as a person by the privacy filter.

        Returns:
            Up to 2 absolute URLs on the firm's own site to try (may be empty).
        """
        try:
            raw = self._ask(_PAGE_FINDER_PROMPT, {"html": html[:_MAX_HTML_CHARS + MARGIN]},
                            Policy.FULL_HTML, {"base_url": base_url}, _MAX_HTML_CHARS, firm)
            data = self._parse_json(raw)
            if not data or not isinstance(data, dict):
                return []
            urls = data.get("suggested_urls", [])
            first = [u for u in urls if isinstance(u, str) and u.startswith("http")][:2]
            # A stranger's team page would name the firm's CEO.
            own = [url for url in first if same_site(url, base_url)]
            for url in first:
                if url not in own:
                    logger.warning(f"Team page {url} is not on the site of {base_url}, "
                                   f"not fetched")
            return own
        except Exception as exc:
            if no_answer_now(exc):
                raise
            logger.error(f"_find_team_page failed for {base_url}: {exc}")
            return []

    def _extract_ceo(self, page_text: str, page_url: str, firm: str = "") -> dict:
        """AI call #2: extract CEO from page text.

        Args:
            page_text: Plain text of the page (BeautifulSoup-extracted).
            page_url: URL of the page (for context in the prompt).
            firm: The firm's own name as the database holds it: never
                removed as a person by the privacy filter.

        Returns:
            Result dict (always contains found/confidence keys).
        """
        try:
            # The CEO's name and the firm's email are what it is for.
            raw = self._ask(_CEO_EXTRACT_PROMPT,
                            {"page_text": page_text[:_MAX_TEXT_CHARS + MARGIN]},
                            Policy.MINIMISE, {"page_url": page_url}, _MAX_TEXT_CHARS, firm)
            data = self._parse_json(raw)
            if not data or not isinstance(data, dict):
                return self._result(found=False)
            return self._result(
                found=bool(data.get("found", False)),
                ceo_name=data.get("ceo_name") or None,
                ceo_title=data.get("ceo_title") or None,
                ceo_gender=data.get("ceo_gender") or None,
                confidence=float(data.get("confidence", 0.0)),
            )
        except Exception as exc:
            if no_answer_now(exc):
                raise
            logger.error(f"_extract_ceo failed for {page_url}: {exc}")
            return self._result(found=False, error=str(exc))

    def _ask(self, path: str, values: dict[str, str], pii: Policy, url: dict[str, str],
             limit: int, firm: str) -> str:
        """Send a prompt file with its values; the answer text, placeholders restored.

        Args:
            path: The prompt file.
            values: The page text for its slots, cut to *limit* after the filter.
            pii: What the privacy filter removes from *values*.
            url: The page's URL for its slot; URLs are not filtered.
            limit: Characters of each value the AI gets at most.
            firm: The firm's own name as the database holds it: never
                removed as a person by the privacy filter.

        Raises:
            LLMError: Through the LLM client: see :mod:`shared.llm.retry`;
                ``PRIVACY_GATE`` when the filter is on and unavailable.
        """
        result = self._llm.generate(path, values, task="enrichment", pii=pii, keep=[firm],
                                    fixed=url, limit=limit, gate=self._gate,
                                    on_event=self._on_event)
        return restore_exact(result.text, result.placeholders)

    # =========================================================================
    # PRIVATE — HELPERS
    # =========================================================================

    def _html_to_text(self, html: str) -> str:
        """Convert HTML to plain text, stripping boilerplate tags.

        Args:
            html: Raw HTML string.

        Returns:
            Cleaned, space-collapsed plain text (max _MAX_TEXT_CHARS chars).
        """
        soup = BeautifulSoup(html, "html.parser")
        for tag in soup(["script", "style", "nav", "footer", "header", "aside"]):
            tag.decompose()
        text = " ".join(soup.get_text(separator=" ", strip=True).split())
        return text[:_MAX_TEXT_CHARS]

    def _parse_json(self, text: str) -> dict | None:
        """Parse JSON object from the AI answer, handling markdown fences.

        Args:
            text: Raw answer text.

        Returns:
            Parsed dict, or None on failure.
        """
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
        except json.JSONDecodeError as exc:
            logger.error(f"JSON parse failed: {exc}\nRaw (first 300): {text[:300]}")
            return None

    def _result(
        self,
        found: bool,
        ceo_name: str | None = None,
        ceo_title: str | None = None,
        ceo_gender: str | None = None,
        confidence: float = 0.0,
        source_url: str | None = None,
        error: str | None = None,
    ) -> dict:
        """Build a normalised result dict.

        Args:
            found: Whether a CEO was found.
            ceo_name: Full name (first + last).
            ceo_title: Job title string.
            ceo_gender: 'Herr' | 'Frau' | None.
            confidence: The AI's confidence score 0.0–1.0.
            source_url: Page URL where CEO was found.
            error: Error message if fetch/parse failed.

        Returns:
            Normalised result dict.
        """
        return {
            "found": found,
            "ceo_name": ceo_name,
            "ceo_title": ceo_title,
            "ceo_gender": ceo_gender,
            "confidence": confidence,
            "source_url": source_url,
            "error": error,
        }
