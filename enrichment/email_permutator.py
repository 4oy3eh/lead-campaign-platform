#!/usr/bin/env python3
"""Email permutation generator for SMTP-based email guessing.

Pure logic, no I/O. Given a CEO's first name, last name, and a company domain,
produce an ordered list of the most likely personal email addresses to probe
via SMTP ``RCPT TO`` (see :mod:`enrichment.smtp_verifier`).

The caller is responsible for the eligibility gate: this module only attempts a
split when ``ceo_name`` is exactly two words. Names with three or more words
(multiple given names / compound names) are intentionally rejected by
:func:`split_ceo_name` because the first/last boundary is ambiguous and would
produce unreliable candidates.

Patterns are ordered most-likely first, tuned for German SMB email conventions:
    vorname.nachname@   v.nachname@   vnachname@   vornamenachname@
    nachname.vorname@   nachname@     vorname@

German umlauts are transliterated (ä→ae, ö→oe, ü→ue, ß→ss) and all output is
lowercased and ASCII-only.
"""
from __future__ import annotations

import re
import unicodedata

# Umlaut / eszett transliteration applied before ASCII folding.
_TRANSLIT = {
    "ä": "ae", "ö": "oe", "ü": "ue", "ß": "ss",
    "Ä": "ae", "Ö": "oe", "Ü": "ue",
}

# Characters allowed in the local part after normalisation (letters, dot, hyphen).
# Hyphens are kept because German hyphenated surnames (e.g. "Sommer-Beispiel")
# commonly appear verbatim in the email local part: sommer-beispiel@.
_INVALID_LOCAL_CHARS = re.compile(r"[^a-z.\-]")


def _transliterate(text: str) -> str:
    """Transliterate German special characters and fold remaining accents to ASCII.

    Args:
        text: A raw name fragment, possibly containing umlauts or other accents.

    Returns:
        A lowercase ASCII string with umlauts expanded (ä→ae) and any remaining
        accented characters stripped to their base letter.
    """
    for src, dst in _TRANSLIT.items():
        text = text.replace(src, dst)
    # Decompose remaining accents (é→e, ç→c, …) and drop combining marks.
    decomposed = unicodedata.normalize("NFKD", text)
    stripped = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    return stripped.lower()


def _clean_local_fragment(fragment: str) -> str:
    """Normalise one name fragment into a usable email local-part token.

    Transliterates, lowercases, and removes any character that is not a letter
    or dot (spaces, hyphens, apostrophes, digits).

    Args:
        fragment: A first or last name, possibly with punctuation.

    Returns:
        A cleaned token, or an empty string if nothing usable remains.
    """
    cleaned = _INVALID_LOCAL_CHARS.sub("", _transliterate(fragment.strip()))
    return cleaned.strip(".-")


def split_ceo_name(ceo_name: str | None) -> tuple[str, str] | None:
    """Split a CEO full name into (first, last) only when it is exactly two words.

    This enforces the project's eligibility rule: guessing is attempted solely
    for names that split cleanly into one given name and one surname. Empty,
    single-word, and three-or-more-word names return ``None``.

    Args:
        ceo_name: The raw ``ceo_name`` value from the company record.

    Returns:
        A ``(first, last)`` tuple of cleaned ASCII tokens, or ``None`` if the
        name is not exactly two usable words.
    """
    if not ceo_name:
        return None
    parts = ceo_name.strip().split()
    if len(parts) != 2:
        return None
    first = _clean_local_fragment(parts[0])
    last = _clean_local_fragment(parts[1])
    if not first or not last:
        return None
    return first, last


def generate_candidates(first: str, last: str, domain: str) -> list[str]:
    """Build an ordered list of candidate email addresses for one person.

    Candidates are ordered most-likely-first for German SMB conventions and
    deduplicated while preserving that order.

    Args:
        first: Cleaned first-name token (lowercase ASCII). May be empty.
        last: Cleaned last-name token (lowercase ASCII). May be empty.
        domain: Bare company domain, e.g. ``"firma.de"`` (no scheme, no ``@``).

    Returns:
        Ordered, de-duplicated list of ``local@domain`` candidates. Empty if
        either name token or the domain is missing.
    """
    first = _clean_local_fragment(first)
    last = _clean_local_fragment(last)
    domain = domain.strip().lstrip("@").lower()
    if not first or not last or not domain:
        return []

    # For a hyphenated surname (e.g. "sommer-beispiel") the component before
    # the hyphen is the primary surname by German convention, so it drives the
    # main candidates (greta.sommer@). The full and collapsed forms are added
    # as lower-priority fallbacks below.
    primary_last = last.split("-", 1)[0] if "-" in last else last

    local_parts = [
        f"{first}.{primary_last}",
        f"{first[0]}.{primary_last}",
        f"{first[0]}{primary_last}",
        f"{first}{primary_last}",
        f"{primary_last}.{first}",
        primary_last,
        first,
    ]

    if "-" in last:
        collapsed = last.replace("-", "")
        local_parts += [
            f"{first}.{last}",       # greta.sommer-beispiel
            last,                    # sommer-beispiel
            f"{first}.{collapsed}",  # greta.sommerbeispiel
            collapsed,
        ]

    seen: set[str] = set()
    candidates: list[str] = []
    for local in local_parts:
        local = local.strip(".-")
        if not local or local in seen:
            continue
        seen.add(local)
        candidates.append(f"{local}@{domain}")
    return candidates


def candidates_for_company(ceo_name: str | None, domain: str) -> list[str]:
    """Convenience wrapper: split a CEO name and build candidates in one call.

    Args:
        ceo_name: Raw ``ceo_name`` from the company record.
        domain: Bare company domain (no scheme, no ``@``).

    Returns:
        Ordered candidate list, or an empty list if the name is not exactly two
        usable words (and therefore ineligible for guessing).
    """
    split = split_ceo_name(ceo_name)
    if not split:
        return []
    first, last = split
    return generate_candidates(first, last, domain)
