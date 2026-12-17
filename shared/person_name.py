#!/usr/bin/env python3
"""Validity check for a scraped contact person's name.

The ``ceo_name`` column is filled by scrapers and by AI extraction, and it does
not always hold a person. When it holds the salutation instead of the name
("Herr"), every greeting built from it doubles up — "Sehr geehrter Herr Herr,"
went out to real recipients. The same values also reach the PDF address block.

A value that is markup, a link or a sentence from a website is no name either.

One check, used by every place that turns ``ceo_name`` into a salutation, so all
outputs agree on what counts as a usable name.
"""

from __future__ import annotations

import re

#: Values that are a salutation, a placeholder or a null marker rather than a
#: person's name. Compared against the whole (lower-cased) value, so real
#: surnames that merely start with one of them — Herrmann, Frauenknecht — are
#: unaffected.
#:
#: Callers must pass the FULL name, never the last token on its own: "Herr" is
#: also a German surname, and "Volkmar Herr" is a real person who has to be
#: addressed as "Sehr geehrter Herr Herr,". Only a name that is nothing but a
#: salutation is unusable.
UNUSABLE_PERSON_NAMES = frozenset({
    # Salutations stored in the name column
    "herr", "herrn", "frau", "damen", "herren", "damen und herren",
    # Placeholders written by the collection scripts
    "unbekannt", "unknown", "unavailable", "n/a", "na", "none", "null", "-",
})

#: What no person's name contains: markup, template braces, an address, a link.
_NOT_IN_A_NAME = re.compile(r"[<>{}@]|://|www\.", re.IGNORECASE)

#: Longest usable name, in characters and in words (:func:`_name_words`). Both
#: leave room for several managing directors with their titles in one field.
MAX_NAME_CHARS = 120
MAX_NAME_WORDS = 10

#: Words between two names of one field.
_JOINERS = frozenset({"und", "and", "sowie", "&", "/", "-", "+"})


def _name_words(value: str) -> int:
    """The words of *value* that are names: no titles, no joiners.

    An abbreviation ("Dr.", "Dipl.-Ing.", "h.c.") and a degree's addition in
    brackets ("(FH)") do not count, so a title never costs a name its place.
    """
    return sum(1 for word in value.split()
               if word.casefold() not in _JOINERS
               and not word.rstrip(",;").endswith(".")
               and not (word.startswith("(") and word.rstrip(",;").endswith(")")))


def is_usable_person_name(value: str | None) -> bool:
    """Return True when *value* can be used as a person's name in a salutation.

    Args:
        value: The full ``ceo_name`` as stored in the database. Pass the whole
            name — a last name checked alone would reject the surname "Herr".

    Returns:
        False for an empty value, a bare salutation word or a placeholder, and
        for text that is no name: markup, braces, an e-mail address, a link, or
        longer than :data:`MAX_NAME_CHARS` / :data:`MAX_NAME_WORDS`. The
        caller should fall back to "Sehr geehrte Damen und Herren" or to
        "z. Hd. der Geschäftsführung".
    """
    if not value or value.strip().lower() in UNUSABLE_PERSON_NAMES:
        return False
    return (len(value.strip()) <= MAX_NAME_CHARS
            and _NOT_IN_A_NAME.search(value) is None
            and _name_words(value) <= MAX_NAME_WORDS)


#: The only two values ``companies.ceo_gender`` may hold besides NULL — the
#: column carries a CHECK constraint to that effect.
KNOWN_GENDERS = ("Herr", "Frau")


def gendered_salutation(gender: str | None) -> str | None:
    """Return the German opening for *gender*, or None when it is unknown.

    A missing gender is not a reason to guess: defaulting to "Sehr geehrter
    Herr" addresses every woman whose row lacks the field as a man. Callers
    that get None fall back to "Sehr geehrte Damen und Herren,".

    This case is reachable whenever a campaign runs without requiring a
    contact person — ordinary in the e-mail-only lead mode, where the field
    is usually empty because it is found on the website.

    Args:
        gender: Raw ``ceo_gender`` value.

    Returns:
        ``'Sehr geehrter Herr'``, ``'Sehr geehrte Frau'``, or None.
    """
    value = (gender or "").strip()
    if value == "Herr":
        return "Sehr geehrter Herr"
    if value == "Frau":
        return "Sehr geehrte Frau"
    return None
