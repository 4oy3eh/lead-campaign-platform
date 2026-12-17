"""Single source of truth for the ``{ki_url_text}`` personalization token.

The AI personalization paragraph is injected into templates via the
``{ki_url_text}`` placeholder. An optional language suffix —
``{ki_url_text:english}``, ``{ki_url_text:russian}``, … — tells the Gemini
prompt which language to generate the paragraph in. The suffix is a
*generation-time* hint only: at render time the token resolves to the stored
``ki_url_text`` value regardless of suffix (handled in ``TemplateEngine``).

This module centralizes detection and language extraction so the worker,
the followup builder, and any future caller cannot drift apart.
"""

from __future__ import annotations

import re

# {ki_url_text} or {ki_url_text:LANG} — LANG is free-form (any language name).
KI_TOKEN_RE = re.compile(r"\{ki_url_text(?:\s*:\s*([^{}]+?))?\s*\}")

# Language values that mean "keep the default German prompt" (no override).
_GERMAN_ALIASES = {"de", "deu", "ger", "german", "deutsch", "germany"}


def uses_ki_token(content: str | None) -> bool:
    """Return True if *content* contains a ``{ki_url_text}`` token (any suffix).

    Args:
        content: Template text to inspect.
    """
    return bool(content) and KI_TOKEN_RE.search(content) is not None


def ki_language(content: str | None) -> str | None:
    """Return the language requested by the first ``{ki_url_text:LANG}`` token.

    Args:
        content: Template text to inspect.

    Returns:
        The trimmed language string, or ``None`` when the token has no suffix
        (default German) or no token is present.
    """
    if not content:
        return None
    match = KI_TOKEN_RE.search(content)
    if not match:
        return None
    lang = (match.group(1) or "").strip()
    return lang or None


def is_german(language: str | None) -> bool:
    """Return True if *language* is empty or a German alias (= default prompt)."""
    return not language or language.strip().lower() in _GERMAN_ALIASES
