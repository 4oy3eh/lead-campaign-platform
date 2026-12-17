#!/usr/bin/env python3
"""
Gemini Service - the AI paragraph (KI-Text) of a campaign letter.

Fetches the firm's website, assembles the prompt and sends it through the
LLM client (:mod:`shared.llm`), which owns the ordered key list, the waits,
Stop and Pause.
"""

import json
import logging
import os
from typing import Callable, List, Optional

from bs4 import BeautifulSoup
from shared.app_config import LlmConfig
from shared.paths import get_resource_path
from shared.ki_text_failures import TextRefusedError, WebsiteFetchError, failure_info
from shared.http_fetcher import FetchFailure, fetch_with_diagnostics
from shared.ki_intro import is_default_intro, resolve_intro_phrase
from shared.llm.client import LLMClient
from shared.llm.errors import LLMError
from shared.llm.failover import FailoverList, list_entries
from shared.llm.gate import Gate
from shared.llm.pii import MARGIN, Policy, has_placeholder, restore
from shared.llm.retry import LLMEvent

from workers.paragraph_check import refusal

logger = logging.getLogger(__name__)

#: Attempts at a paragraph without a placeholder of the privacy filter and
#: without anything the content check refuses (``workers.paragraph_check``).
PARAGRAPH_ATTEMPTS = 3

#: Characters of one page the paragraph is written from.
PAGE_CHARS = 5000


def _never() -> bool:
    return False


class GeminiService:
    """
    Service for generating the AI-personalized paragraph of a letter.

    Features:
    - Website text fetching with smart 403 fallback
    - Prompt loading from file
    - The LLM client's ordered key list, waits and Stop for the call
    """

    def __init__(self, config, llm: Optional[LLMClient] = None):
        """Initialize Gemini service.

        Args:
            config: Config dict with gemini settings.
            llm: The process-wide LLM client (``make_llm``). None builds a
                private one from the entries in ``config['llm']`` (tools and tests).

        Raises:
            ValueError: No AI entry to send the prompt to.
        """
        self.config = config

        # Get Gemini settings from config dict
        gemini_config = config.get('gemini', {})
        if llm is None:
            settings = LlmConfig.model_validate(config.get('llm', {}))
            llm = LLMClient(FailoverList(list_entries(settings)), timeout=settings.timeout)
        if not llm.entries.entries:
            raise ValueError("No AI entry in the settings (llm.entries)")
        self._llm = llm
        raw_prompt = gemini_config.get('prompt_file', 'prompts/ki_personalization.txt')
        # Resolve to absolute path so frozen apps (PyInstaller _internal/) find it
        self.prompt_file = str(get_resource_path(raw_prompt)) if not os.path.isabs(raw_prompt) else raw_prompt
        raw_override = gemini_config.get(
            'language_override_file', 'prompts/ki_language_override.txt'
        )
        self.language_override_file = (
            str(get_resource_path(raw_override))
            if not os.path.isabs(raw_override) else raw_override
        )
        # Opening phrase of the generated paragraph. Substituted into the
        # prompt as {KI_INTRO}; a non-default phrase additionally appends
        # intro_override_file as a high-priority block (see _build_prompt).
        self.intro_phrase = resolve_intro_phrase(gemini_config)
        raw_intro = gemini_config.get(
            'intro_override_file', 'prompts/ki_intro_override.txt'
        )
        self.intro_override_file = (
            str(get_resource_path(raw_intro))
            if not os.path.isabs(raw_intro) else raw_intro
        )

        # Style rules; generate_personalization() does not run them. What must
        # not be sent is checked by workers.paragraph_check.
        try:
            from .validation import PersonalizationValidator
        except ImportError:
            from workers.validation import PersonalizationValidator
        self.validator = PersonalizationValidator(
            strict_mode=True, intro_phrase=self.intro_phrase
        )

        # Load prompt template
        self.prompt_template = self._load_prompt()
        # Optional language-override block, appended when a non-German language
        # is requested via {ki_url_text:LANG}. Loaded once; '{LANGUAGE}' is
        # substituted per call in _build_prompt.
        self.language_override_template = self._load_language_override()
        # Only used when intro_phrase differs from the built-in default.
        self.intro_override_template = self._load_intro_override()

        logger.info(f"✅ Gemini service initialized ({len(llm.entries.entries)} AI entries)")

    def generate_personalization(
        self,
        urls: List[str],
        company_name: str = "",
        on_retry: Optional[Callable[[LLMEvent], None]] = None,
        is_stopped: Optional[Callable[[], bool]] = None,
        language: Optional[str] = None,
        is_paused: Optional[Callable[[], bool]] = None,
    ) -> Optional[str]:
        """Generate the firm's AI paragraph from its website.

        The page text goes through the privacy filter (``Policy.FULL``); the
        firm's own name stays. The answer gets the removed values back; one with
        a placeholder left, or with content a mail must not carry
        (:mod:`workers.paragraph_check`), is asked again (:data:`PARAGRAPH_ATTEMPTS`).

        Args:
            urls: List of website URLs (1-3)
            company_name: The firm's name from the database: in the log, and
                never removed by the privacy filter.
            on_retry: Gets the LLM client's failovers and waits (status line).
            is_stopped: True once the run is stopped; ends every wait.
            language: Optional target language for the paragraph, taken from a
                ``{ki_url_text:LANG}`` template token. ``None`` or a German alias
                keeps the default German prompt; any other value appends a
                language-override block requesting that language.
            is_paused: True while the run is paused; holds the next attempt.

        Returns:
            The paragraph.

        Raises:
            LLMError: From the LLM client: Stop, no entry left
                (``AllEntriesOut``), ``STALLED``, or this firm's request
                failed. Its ``db_message`` names the kind.
            Exception: A website or answer failure, with ``user_message`` and
                ``db_message`` attached; after the last attempt
                ``AI_PLACEHOLDER_LEFT`` or a ``TextRefusedError``.
        """
        try:
            website_texts = self._fetch_texts(urls, company_name)
            prompt, pages = self._build_prompt(website_texts, language=language)
            gate = Gate(is_stopped or _never, is_paused or _never)
            return self._write_paragraph(prompt, pages, company_name, urls, gate, on_retry)
        except LLMError as e:
            logger.error(f"❌ AI failed for {company_name}: {e.db_message}")
            raise
        except Exception as e:
            self._classify_failure(e, company_name)
            raise

    @staticmethod
    def _classify_failure(exc: Exception, company_name: str) -> None:
        """Log a website or answer failure and attach its ``user_message`` and ``db_message``."""
        error_info = failure_info(exc)
        logger.error(
            f"❌ AI failed for {company_name}: "
            f"{error_info.status} ({error_info.code}) - {error_info.user_message}"
        )
        # The concrete cause goes to the database and the status line.
        # Any exception type can arrive here, so the attributes are set dynamically.
        setattr(exc, "user_message", error_info.user_message)
        setattr(exc, "db_message", error_info.db_message())

    def _fetch_texts(self, urls: List[str], company_name: str) -> List[dict]:
        """Fetch the website texts the paragraph is written from.

        Raises:
            WebsiteFetchError: No URL returned usable text; classified by the
                first failure, every URL's cause in the message.
        """
        logger.info(f"📄 Fetching {len(urls)} URLs for {company_name}...")
        website_texts = []
        fetch_errors = []
        for url in urls:
            try:
                text = self._fetch_website(url)
                if text and len(text) > 100:
                    # Cut to PAGE_CHARS by the LLM client, after the filter.
                    website_texts.append({'url': url,
                                          'text': text[:PAGE_CHARS + MARGIN]})
                else:
                    fetch_errors.append(WebsiteFetchError(
                        f"content too short ({len(text or '')} chars) {url}",
                        http_code=1002, url=url,
                    ))
            except WebsiteFetchError as e:
                fetch_errors.append(e)
            except Exception as e:
                fetch_errors.append(WebsiteFetchError(
                    f"{type(e).__name__}: {e} ({url})", http_code=1001, url=url,
                ))
        if website_texts:
            return website_texts
        error_detail = (
            "; ".join(str(e) for e in fetch_errors)
            if fetch_errors else "no URLs returned content"
        )
        agg_code = fetch_errors[0].http_code if fetch_errors else 1001
        logger.error(f"❌ No website content for {company_name} ({error_detail})")
        raise WebsiteFetchError(error_detail, http_code=agg_code)

    def _write_paragraph(self, prompt: str, pages: dict[str, str], company_name: str,
                         urls: List[str], gate: Gate,
                         on_retry: Optional[Callable[[LLMEvent], None]]) -> str:
        """Ask until the paragraph holds no placeholder and passes the content check.

        Args:
            prompt: The prompt with a ``{page_N}`` slot per page.
            pages: The page texts for the slots.
            company_name: The firm's name from the database (kept).
            urls: The firm's website: its own links may stay.
            gate: Stop and Pause of the run.
            on_retry: Gets the LLM client's failovers and waits.

        Raises:
            LLMError: From the LLM client.
            Exception: ``AI_EMPTY_RESPONSE``, ``AI_JSON_PARSE_ERROR``, or
                after :data:`PARAGRAPH_ATTEMPTS` what the last answer was
                refused for: ``AI_PLACEHOLDER_LEFT`` or a ``TextRefusedError``.
        """
        keep = [company_name] if company_name else []
        refused = None
        for attempt in range(1, PARAGRAPH_ATTEMPTS + 1):
            result = self._llm.generate_prompt(
                prompt, pages, task="ki_text", pii=Policy.FULL, keep=keep, limit=PAGE_CHARS,
                gate=gate, on_event=on_retry)
            paragraph = restore(self._paragraph(result.text, company_name),
                                result.placeholders)
            placeholder = has_placeholder(paragraph)
            refused = None if placeholder else refusal(paragraph, urls)
            if not placeholder and refused is None:
                logger.info(f"✅ Generated {len(paragraph.split())} words for {company_name} "
                            f"(AI entry {result.entry.number}, {result.model})")
                return paragraph
            # The reason only: the refused text itself is never logged.
            problem = f"was refused: {refused.value}" if refused else "kept a placeholder"
            logger.warning(f"⚠️ AI text for {company_name} {problem} "
                           f"(attempt {attempt} of {PARAGRAPH_ATTEMPTS})")
        if refused is not None:
            raise TextRefusedError(company_name, refused.value)
        raise Exception(f"AI_PLACEHOLDER_LEFT: {company_name}: no usable text in "
                        f"{PARAGRAPH_ATTEMPTS} answers, the last kept a placeholder")

    @staticmethod
    def _paragraph(answer: str, company_name: str) -> str:
        """The ``paragraph`` of the model's JSON answer.

        Raises:
            Exception: ``AI_EMPTY_RESPONSE`` or ``AI_JSON_PARSE_ERROR``.
        """
        if not answer or answer.strip() == "ERROR":
            raise Exception(f"AI_EMPTY_RESPONSE: Gemini returned ERROR for {company_name}")
        result_text = answer.strip()
        # Clean markdown code blocks if present
        if '```json' in result_text:
            result_text = result_text.split('```json')[1].split('```')[0].strip()
        elif '```' in result_text:
            result_text = result_text.split('```')[1].split('```')[0].strip()
        try:
            data = json.loads(result_text)
        except json.JSONDecodeError as e:
            logger.debug(f"Raw response (first 200 chars): {result_text[:200]}")
            raise Exception(f"AI_JSON_PARSE_ERROR: {company_name}: {e}") from e
        paragraph = data.get('paragraph', '') if isinstance(data, dict) else ''
        if not paragraph:
            raise Exception(f"AI_EMPTY_RESPONSE: Empty paragraph in JSON for {company_name}")
        return paragraph.strip()

    # FetchFailure.kind → 1000-series classification code (catalog in
    # shared/ki_text_failures.py). Raw HTTP statuses stay in the message only.
    _FETCH_KIND_TO_CODE = {
        'http': 1001,
        'blocked': 1001,
        'empty_body': 1002,
        'timeout': 1005,
        'connection': 1006,
        'ssl': 1006,
        'error': 1001,
    }

    def _fetch_website(self, url: str) -> str:
        """
        Fetch website and return clean text (HTML stripped via BeautifulSoup).

        Delegates raw fetching to shared.http_fetcher.fetch_with_diagnostics,
        then extracts visible text by removing script/style/nav/footer/header tags.

        Raises:
            WebsiteFetchError: if the page could not be fetched, carrying the
                1000-series classification code and the concrete cause
                (HTTP status, timeout, DNS …) in the message.
        """
        result = fetch_with_diagnostics(url, timeout=10)
        if isinstance(result, FetchFailure):
            raise WebsiteFetchError(
                result.detail or f"could not fetch {url}",
                http_code=self._FETCH_KIND_TO_CODE.get(result.kind, 1001),
                url=url,
            )

        soup = BeautifulSoup(result.html, 'html.parser')
        for tag in soup(['script', 'style', 'nav', 'footer', 'header']):
            tag.decompose()
        text = ' '.join(soup.get_text(separator=' ', strip=True).split())

        logger.debug(f"Extracted {len(text)} chars of text from {url}")
        return text
    
    def _build_prompt(self, website_texts: List[dict],
                      language: Optional[str] = None) -> tuple[str, dict[str, str]]:
        """
        Build the prompt with a slot per website text.

        The texts are values for the LLM client, which runs them through the
        privacy filter; the prompt template and the URLs are not page text.

        Args:
            website_texts: List of {url, text} dicts
            language: Optional target language ({ki_url_text:LANG}); appends a
                language-override block when set to a non-German value.

        Returns:
            The prompt with ``{page_1}``, ``{page_2}`` … slots, and the texts
            for them.
        """
        # Start with template
        prompt = self.prompt_template + "\n\n"

        # Add URL list
        prompt += "URLs:\n"
        for item in website_texts:
            prompt += f"- {item['url']}\n"

        prompt += "\n\nWebsite content:\n\n"

        # Add website texts
        pages = {}
        for i, item in enumerate(website_texts, 1):
            prompt += f"=== URL {i}: {item['url']} ===\n"
            prompt += "{page_" + str(i) + "}"
            pages[f"page_{i}"] = item['text']
            prompt += "\n\n"

        # Intro override before the language one: when both are active the
        # language block has the final word and the phrase gets translated.
        intro_override = self._intro_override()
        if intro_override:
            prompt += "\n" + intro_override + "\n"

        # Language override LAST so it takes precedence over the German examples.
        override = self._language_override(language)
        if override:
            prompt += "\n" + override + "\n"

        return prompt, pages

    def _intro_override(self) -> str:
        """Return the filled-in intro-override block, or '' for the default phrase.

        A default install gets an empty string here, which keeps the assembled
        prompt byte-identical to the one that shipped before the opening phrase
        became configurable.
        """
        if is_default_intro(self.intro_phrase):
            return ""
        block = self.intro_override_template.replace(
            "{INTRO_PHRASE}", self.intro_phrase
        )
        logger.info(f"✏️ Personalization intro override → {self.intro_phrase!r}")
        return block

    def _apply_intro(self, text: str) -> str:
        """Substitute the {KI_INTRO} token in a loaded prompt file.

        Args:
            text: Raw contents of a prompt file.

        Returns:
            The text with every {KI_INTRO} replaced by the configured phrase.
        """
        return text.replace("{KI_INTRO}", self.intro_phrase)

    def _load_intro_override(self) -> str:
        """Load the intro-override block (with an {INTRO_PHRASE} placeholder).

        Returns a minimal inline fallback if the file is missing, so a custom
        phrase still reaches the model.
        """
        try:
            with open(self.intro_override_file, 'r', encoding='utf-8') as f:
                template = f.read()
            logger.info(f"✅ Loaded intro override from {self.intro_override_file}")
            return template
        except Exception as e:
            logger.warning(
                f"⚠️ Could not load intro override from "
                f"{self.intro_override_file}: {e} — using inline fallback"
            )
            return (
                'INTRO OVERRIDE (höchste Priorität): Der "paragraph" beginnt '
                'EXAKT mit "{INTRO_PHRASE}". Die Beispiele oben verwenden eine '
                'andere Einleitung — übernimm von ihnen nur Stil und Detailtiefe, '
                'nicht die Wortstellung. Führe den ersten Satz grammatikalisch '
                'korrekt für diese Einleitung weiter. Alle übrigen Regeln '
                '(60-90 Wörter, verbotene Muster, JSON-Format) bleiben unverändert.'
            )

    def _language_override(self, language: Optional[str]) -> str:
        """Return the filled-in language-override block, or '' for default German.

        Args:
            language: Target language from a ``{ki_url_text:LANG}`` token.
        """
        try:
            from .ki_text import is_german
        except ImportError:
            from workers.ki_text import is_german
        if language is None or is_german(language):  # None is German too
            return ""
        block = self.language_override_template.replace("{LANGUAGE}", language.strip())
        logger.info(f"🌍 Personalization language override → {language.strip()}")
        return block
    
    def _load_language_override(self) -> str:
        """Load the language-override block (with a {LANGUAGE} placeholder).

        Returns a minimal inline fallback if the file is missing so a non-German
        request still produces foreign-language output.
        """
        try:
            with open(self.language_override_file, 'r', encoding='utf-8') as f:
                template = self._apply_intro(f.read())
            logger.info(f"✅ Loaded language override from {self.language_override_file}")
            return template
        except Exception as e:
            logger.warning(
                f"⚠️ Could not load language override from "
                f"{self.language_override_file}: {e} — using inline fallback"
            )
            return (
                "LANGUAGE OVERRIDE (highest priority): write the JSON field "
                "\"paragraph\" exclusively in {LANGUAGE}. Translate the mandatory "
                "opening phrase naturally into {LANGUAGE}. All other rules "
                "(60-90 words, forbidden patterns, JSON format) stay unchanged."
            )

    def _load_prompt(self) -> str:
        """Load prompt template from file"""
        try:
            with open(self.prompt_file, 'r', encoding='utf-8') as f:
                prompt = self._apply_intro(f.read())

            logger.info(f"✅ Loaded prompt from {self.prompt_file}")
            return prompt

        except Exception as e:
            logger.error(f"❌ Failed to load prompt from {self.prompt_file}: {e}")
            # Fallback to minimal prompt
            return f"""Du bist professioneller Texter für B2B-Akquise im deutschen Sie-Stil.

Erstelle EINEN Absatz mit 3-5 Sätzen.

Pflichtanfang: "{self.intro_phrase} "

Anforderungen:
- 55-90 Wörter
- 2-4 konkrete Details aus Webseiten
- Authentisch und menschlich
- Keine generischen Floskeln

Gib NUR den fertigen Absatz aus - nichts anderes."""


# ============================================================================
# USAGE EXAMPLE
# ============================================================================

if __name__ == "__main__":
    print("Gemini Service - use in EmailWorker")