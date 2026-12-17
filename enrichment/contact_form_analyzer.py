#!/usr/bin/env python3
"""
ContactFormAnalyzer — hybrid contact form detector.

New pipeline (max 2 Gemini calls per company):

  Step 1 — Gemini finds the contact-page URL (cheap, 1 call).
           Returns {form_on_current_page, suggested_urls}.

  Step 2 — HtmlFormParser parses the page HTML (free, deterministic).
           Handles Divi / CF7 / Gravity / generic forms without AI.

  Step 3 — Gemini fallback ONLY when parser fails:
           • is_js_only=True  → render with Playwright, then parser again
           • parser found 0 fields but <form> exists → Gemini call #2 to
             analyse the unusual structure

This reduces average Gemini calls from 2 to 1 and eliminates hallucinated
field names that caused silent form failures.
"""

import json
import logging
from collections.abc import Callable
from datetime import datetime, timezone

from enrichment.html_form_parser import HtmlFormParser
from shared.http_fetcher import fetch_raw_html, fetch_with_redirect_info
from shared.llm.errors import no_answer_now
from shared.llm.gate import Gate
from shared.llm.pii import MARGIN, Policy, restore_exact
from shared.llm.retry import LLMEvent
from shared.org_key import same_site

logger = logging.getLogger(__name__)

_parser = HtmlFormParser()

_SUGGEST_PROMPT = 'prompts/contact_suggest_pages.txt'
_ANALYZE_PROMPT = 'prompts/contact_analyze_form.txt'
#: Characters of a page's HTML the AI gets at most.
_MAX_HTML_CHARS = 100_000


def _own_pages(urls: list[str], website: str, final_url: str) -> list[str]:
    """The pages of *urls* on the firm's own site; the others are logged and left out.

    Args:
        urls: The contact pages the AI suggested.
        website: The firm's website.
        final_url: Its homepage after redirects.
    """
    own = [url for url in urls if same_site(url, website, final_url)]
    for url in urls:
        if url not in own:
            logger.warning(f"Contact page {url} is not on the site of {website}, not fetched")
    return own


class ContactFormAnalyzer:
    """Hybrid contact-form analyzer: the AI for URL discovery, parser for fields.

    Attributes:
        on_status: Optional callable(str) — set by caller to forward status
                   messages to the UI.
        gate:      Stop and Pause of the run that owns the analyser, for the
                   LLM client's waits; set by that run (default: never).
        on_event:  Gets the LLM client's failovers and waits; set by that run.
    """

    def __init__(self, llm: object) -> None:
        """Initialise the analyzer.

        Args:
            llm: The process-wide ``shared.llm.client.LLMClient``; every AI
                call goes through it (its entry list, waits and models).
        """
        self._llm = llm
        self.on_status: object = None
        self.gate = Gate()
        self.on_event: Callable[[LLMEvent], None] | None = None
        logger.info("✅ ContactFormAnalyzer ready (LLM client)")

    # =========================================================================
    # PUBLIC API
    # =========================================================================

    def analyze(self, website: str, firm: str = "") -> dict:
        """Analyse one company website and return form metadata.

        Args:
            website: The company's website.
            firm: The firm's own name as the database holds it: never
                removed as a person by the privacy filter.

        Returns:
            {
              'status':           'ready' | 'none' | 'captcha' | 'js_only' | 'error',
              'contact_page_url': str | None,
              'form_action':      str | None,
              'form_method':      str,
              'form_fields':      dict,
              'has_captcha':      bool,
              'is_js_only':       bool,
              'error':            str | None,
              'final_url':        str,  # the homepage after redirects; not on 'error'
            }

            A contact page lies on the firm's own site: its *website* or the
            homepage it redirects to (:func:`shared.org_key.same_site`).
        """
        if not website.startswith(('http://', 'https://')):
            website = 'https://' + website

        # ── Step 1: fetch homepage ────────────────────────────────────────────
        home_result = fetch_with_redirect_info(website)
        if not home_result:
            return self._result('error', error='Homepage unreachable')
        result = self._analyze_home(website, home_result.html, home_result.final_url, firm)
        return {**result, 'final_url': home_result.final_url}

    def _analyze_home(self, website: str, home_html: str, home_final_url: str,
                      firm: str) -> dict:
        """Steps 2-5 of :meth:`analyze`, on the fetched homepage.

        Args:
            website: The firm's website, with a scheme.
            home_html: The homepage's HTML.
            home_final_url: The homepage's URL after redirects.
            firm: The firm's own name, never removed by the privacy filter.

        Returns:
            The result of :meth:`analyze`, without ``final_url``.
        """
        # ── Step 2: try parser on homepage first (free) ───────────────────────
        home_parsed = _parser.parse(home_html, home_final_url)
        if home_parsed['found']:
            logger.info(f"Parser found form on homepage: {home_final_url}")
            return self._build_result(home_parsed, home_final_url)

        # ── Step 3: Gemini call #1 — find the contact page URL ────────────────
        lookup = self._find_contact_urls(home_html, home_final_url, firm)

        # ── Step 4: if Gemini says form is on current page, try parser again
        #            with full homepage (maybe we missed something)
        if lookup.get('form_on_current_page'):
            logger.info(f"Gemini says form on homepage, re-checking: {home_final_url}")
            return self._evaluate_page(home_html, home_final_url, firm)

        # ── Step 5: try each suggested URL on the firm's own site ────────────
        candidates = _own_pages(lookup.get('suggested_urls', []), website, home_final_url)
        logger.info(f"Trying {len(candidates)} candidate(s) for {website}: {candidates}")

        for url in candidates:
            html = fetch_raw_html(url)
            if not html:
                logger.debug(f"Candidate unreachable: {url}")
                continue
            result = self._evaluate_page(html, url, firm)
            if result['status'] != 'none':
                logger.info(f"Found form at: {url}")
                return result

        return self._result('none')

    # =========================================================================
    # PRIVATE — PAGE EVALUATION
    # =========================================================================

    def _evaluate_page(self, html: str, url: str, firm: str = "") -> dict:
        """Try parser → Playwright (js_only) → Gemini fallback on one page.

        *firm* is the firm's own name, never removed by the privacy filter.
        """

        # 1. Parser (fast, free)
        parsed = _parser.parse(html, url)
        if parsed['found']:
            return self._build_result(parsed, url)

        # 2. Captcha detected by parser even though no form fields found
        if parsed['has_captcha']:
            return self._result('captcha', contact_url=url)

        # 3. JS-only: render with Playwright, then re-parse
        if parsed['is_js_only']:
            pw_html = self._playwright_render(url)
            if pw_html:
                pw_parsed = _parser.parse(pw_html, url)
                if pw_parsed['found']:
                    logger.info(f"Parser found form after Playwright render: {url}")
                    return self._build_result(pw_parsed, url)
                # Still not found after render — try Gemini on rendered HTML
                gemini_result = self._gemini_analyze(pw_html, url, firm)
                if gemini_result['found']:
                    return self._build_result(gemini_result, url)
            return self._result('js_only', contact_url=url)

        # 4. Parser found a <form> but could not classify fields →
        #    Gemini fallback on raw HTML
        soup_has_form = '<form' in html.lower()
        if soup_has_form:
            logger.info(f"Parser found <form> but no usable fields — Gemini fallback: {url}")
            gemini_result = self._gemini_analyze(html, url, firm)
            if gemini_result['found']:
                return self._build_result(gemini_result, url)
            if gemini_result.get('has_captcha'):
                return self._result('captcha', contact_url=url)

        return self._result('none')

    def _build_result(self, form: dict, contact_url: str) -> dict:
        """Convert a parser/Gemini form dict to a canonical result."""
        if form.get('has_captcha') and not form.get('found'):
            return self._result('captcha', contact_url=contact_url)
        return self._result('ready', contact_url=contact_url, form=form)

    # =========================================================================
    # PRIVATE — GEMINI CALLS
    # =========================================================================

    def _find_contact_urls(self, html: str, base_url: str, firm: str = "") -> dict:
        """Gemini call #1: find the contact-page URL.

        Returns:
            {'form_on_current_page': bool, 'suggested_urls': list[str]}
        """
        _default: dict = {'form_on_current_page': False, 'suggested_urls': []}
        try:
            raw    = self._ask(_SUGGEST_PROMPT, html, {'base_url': base_url}, firm)
            result = self._parse_json(raw)
            if not isinstance(result, dict):
                logger.warning(f"_find_contact_urls: unparseable for {base_url}")
                return _default

            urls = result.get('suggested_urls', [])
            result['suggested_urls'] = (
                [u for u in urls if isinstance(u, str) and u.startswith('http')][:1]
                if isinstance(urls, list) else []
            )
            return result
        except Exception as e:
            if no_answer_now(e):
                raise
            logger.error(f"_find_contact_urls failed for {base_url}: {e}")
            return _default

    def _gemini_analyze(self, html: str, page_url: str, firm: str = "") -> dict:
        """Gemini call #2: extract form structure from HTML (fallback only).

        Returns raw Gemini form dict (same schema as parser output).
        """
        _default: dict = {
            'found': False, 'fields': {}, 'has_captcha': False, 'is_js_only': False,
        }
        try:
            raw    = self._ask(_ANALYZE_PROMPT, html, {'page_url': page_url}, firm)
            result = self._parse_json(raw)
            if not isinstance(result, dict):
                logger.warning(f"_gemini_analyze: unparseable for {page_url}")
                return _default
            return result
        except Exception as e:
            if no_answer_now(e):
                raise
            logger.error(f"_gemini_analyze failed for {page_url}: {e}")
            return _default

    def _ask(self, path: str, html: str, url: dict[str, str], firm: str) -> str:
        """Send a prompt file with the page; the answer text, placeholders restored.

        Both prompts get page HTML (contact links, the form), which the
        privacy filter handles as such (``FULL_HTML``). The answer gets the
        originals back: a hidden field's value or a ``mailto:`` action the
        form needs must be the page's own, never a placeholder.

        Args:
            path: The prompt file.
            html: The page's HTML; the AI gets at most its first 100,000
                characters, cut after the filter.
            url: The page's URL for its slot; URLs are not filtered.
            firm: The firm's own name as the database holds it: never
                removed as a person by the privacy filter.

        Raises:
            LLMError: Through the LLM client: see :mod:`shared.llm.retry`;
                ``PRIVACY_GATE`` when the filter is on and unavailable.
        """
        result = self._llm.generate(path, {'html': html[:_MAX_HTML_CHARS + MARGIN]},
                                    task="enrichment", pii=Policy.FULL_HTML, keep=[firm],
                                    fixed=url, limit=_MAX_HTML_CHARS, gate=self.gate,
                                    on_event=self.on_event)
        return restore_exact(result.text, result.placeholders)

    # =========================================================================
    # PRIVATE — PLAYWRIGHT RENDER
    # =========================================================================

    def _playwright_render(self, url: str) -> str | None:
        """Render page with headless Chromium; return HTML or None."""
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            logger.info("Playwright not installed, skipping JS fallback")
            return None

        from shared.playwright_setup import german_stealth

        try:
            with sync_playwright() as p:
                browser = p.chromium.launch(
                    headless=False,
                    args=[
                        '--disable-blink-features=AutomationControlled',
                        '--no-sandbox',
                        '--window-size=1280,900',
                        '--window-position=-32000,-32000',
                    ],
                )
                context = browser.new_context(
                    locale='de-DE',
                    viewport={'width': 1280, 'height': 900},
                    user_agent=(
                        'Mozilla/5.0 (Windows NT 10.0; Win64; x64) '
                        'AppleWebKit/537.36 (KHTML, like Gecko) '
                        'Chrome/131.0.0.0 Safari/537.36'
                    ),
                )
                # The same stealth and locale as the form sender, so both see the same page.
                stealth = german_stealth()
                if stealth is not None:
                    stealth.apply_stealth_sync(context)
                page = context.new_page()
                page.goto(url, timeout=15000, wait_until='networkidle')
                try:
                    page.wait_for_selector('form', timeout=5000)
                except Exception:
                    pass
                html = page.content()
                browser.close()
                return html
        except Exception as e:
            logger.error(f"Playwright render failed for {url}: {e}")
            return None

    # =========================================================================
    # PRIVATE — HELPERS
    # =========================================================================

    def _parse_json(self, text: str) -> dict | None:
        if not text:
            return None
        cleaned = text.strip()
        if '```' in cleaned:
            parts = cleaned.split('```')
            if len(parts) >= 3:
                cleaned = parts[1]
                if cleaned.startswith('json'):
                    cleaned = cleaned[4:]
                cleaned = cleaned.strip()
        cleaned = cleaned.strip('`').strip()
        if not cleaned.startswith('{'):
            start = cleaned.find('{')
            end   = cleaned.rfind('}')
            if start != -1 and end != -1:
                cleaned = cleaned[start:end + 1]
        try:
            return json.loads(cleaned)
        except Exception as e:
            logger.error(f"JSON parse failed: {e}\nRaw (first 300): {text[:300]}")
            return None

    def _result(
        self,
        status: str,
        contact_url: str | None = None,
        form: dict | None = None,
        error: str | None = None,
    ) -> dict:
        form = form or {}
        return {
            'status':           status,
            'contact_page_url': contact_url,
            'form_action':      form.get('form_action'),
            'form_method':      form.get('form_method', 'POST'),
            'form_fields':      form.get('fields', {}),
            'has_captcha':      bool(form.get('has_captcha', False)),
            'is_js_only':       bool(form.get('is_js_only', False)),
            'prepared_at':      datetime.now(timezone.utc).isoformat(),
            'error':            error,
        }
