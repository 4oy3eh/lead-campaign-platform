#!/usr/bin/env python3
"""The opening phrase every AI-generated personalization paragraph starts with.

The paragraph that ``{ki_url_text}`` renders always begins with a fixed
lead-in - historically the hard-coded ``"Aus Ihrer Webseite entnehmen wir,
dass"``. Customers want to word that differently ("Laut Webseite", ...), so the
phrase is a setting; this module is the one place that knows its default and
how to reason about it.

The phrase reaches Gemini at *generation* time, not at render time, because
German couples the lead-in to the word order of the clause that follows it::

    "Aus Ihrer Webseite entnehmen wir, dass MOEVE ... fertigt."   verb-final
    "Laut Webseite fertigt MOEVE ..."                             verb-second

Gluing a different lead-in onto an already generated sentence therefore breaks
the grammar. The model has to write a continuation that fits, which is why the
phrase is substituted into the prompt (``{KI_INTRO}``) rather than into the
template.

Resolution order, mirroring the Gemini API key: ``profile.json`` overrides
``config.json``, an empty value means "not set" and falls back to the default.

Deliberately free of Qt, of the database and of every other project import, so
config, UI, controllers and workers can all agree on it.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

#: What the paragraph has always started with, and what an unset value means.
DEFAULT_KI_INTRO = "Aus Ihrer Webseite entnehmen wir, dass"

#: Config key inside the ``gemini`` block of config.json, and the name of the
#: dict key carried through CampaignRunConfig into GeminiService.
CONFIG_KEY = "intro_phrase"

#: Key in profile.json holding a per-profile override of :data:`CONFIG_KEY`.
PROFILE_KEY = "ki_intro_phrase"

#: A lenient start is only offered when dropping the first word still leaves
#: this many words - enough to be a fingerprint rather than a stray noun.
_MIN_LENIENT_WORDS = 3


def resolve_intro_phrase(gemini_config: Optional[Dict[str, Any]]) -> str:
    """Return the intro phrase configured in a ``gemini`` config block.

    Args:
        gemini_config: The ``gemini`` section of config.json, already merged
            with any per-profile override. ``None`` and missing or blank
            values are all treated as "not set".

    Returns:
        The configured phrase stripped of surrounding whitespace, or
        :data:`DEFAULT_KI_INTRO`.
    """
    if not gemini_config:
        return DEFAULT_KI_INTRO
    raw = gemini_config.get(CONFIG_KEY)
    if not isinstance(raw, str):
        return DEFAULT_KI_INTRO
    return raw.strip() or DEFAULT_KI_INTRO


def is_default_intro(phrase: Optional[str]) -> bool:
    """Whether *phrase* is the built-in opening phrase.

    The prompt only carries an override block when this is ``False``, which is
    what keeps a default install's prompt byte-identical to the old one.

    Args:
        phrase: A phrase from :func:`resolve_intro_phrase`, or ``None``.

    Returns:
        ``True`` for ``None``, blank strings and :data:`DEFAULT_KI_INTRO`.
    """
    if phrase is None:
        return True
    return phrase.strip() == DEFAULT_KI_INTRO


def valid_starts(phrase: Optional[str]) -> List[str]:
    """Return the openings a generated paragraph may legitimately begin with.

    Models occasionally drop the first word of a long lead-in ("Aus"), so a
    second, shorter variant is accepted - but only while the remainder is still
    long enough to identify the phrase. For a short phrase such as
    ``"Laut Webseite"`` the remainder would be the single word ``"Webseite"``,
    which would wave through almost any sentence, so no lenient variant is
    offered.

    Args:
        phrase: The configured phrase. ``None`` or blank falls back to
            :data:`DEFAULT_KI_INTRO`.

    Returns:
        Accepted prefixes, strictest first.
    """
    cleaned = (phrase or "").strip() or DEFAULT_KI_INTRO
    starts = [cleaned]
    words = cleaned.split()
    if len(words) - 1 >= _MIN_LENIENT_WORDS:
        starts.append(" ".join(words[1:]))
    return starts
