#!/usr/bin/env python3
"""Which kind of lead a profile works with - the app's two campaign modes.

A profile either writes to companies it has looked at on the web, or it just
mails e-mail addresses. That one choice decides several unrelated things, so it
lives here rather than being re-derived in each of them:

===========================  ===================  =========================
                             ``website``          ``email_only``
===========================  ===================  =========================
Company needs a website      yes                  no
KI-Text (``{ki_url_text}``)  on                   off for the whole run
Contact forms                available            off (a form IS a website)
Enrichment                   works                cannot run (needs a site)
===========================  ===================  =========================

Stored as a STRING in ``profile.json`` under ``campaign.lead_mode``, not as a
boolean: the profile Excel round-trip stringifies every value it exports
(:mod:`shared.profile_excel`), and ``bool("False")`` is ``True`` - a profile
would invert itself on the second import. A string also leaves room for a
third mode without touching every dataclass that carries the decision.

:func:`normalize` never raises and never guesses: anything unknown degrades to
the strict default, so a corrupted or mistyped value can only ever be *more*
careful than the user asked for. The loud complaint about a bad value belongs
where it can still be corrected - the Excel importer.

Deliberately free of Qt, of the database and of every other project import, so
config, UI, controllers, workers and the filter engine can all agree on it.
"""

from __future__ import annotations

from typing import Any, Dict

#: Today's behaviour: a company needs a website to be written to.
LEAD_MODE_WEBSITE = "website"

#: Plain mailing: the website requirement is dropped, KI-Text and contact
#: forms are off. Companies that do have a website are still included - the
#: mode relaxes the filter, it does not invert it.
LEAD_MODE_EMAIL_ONLY = "email_only"

#: Every accepted value, in the order the UI offers them.
LEAD_MODES = (LEAD_MODE_WEBSITE, LEAD_MODE_EMAIL_ONLY)

#: What a profile without the key means. Never changes silently.
DEFAULT_LEAD_MODE = LEAD_MODE_WEBSITE


def normalize(value: Any) -> str:
    """Return a valid lead mode for *value*, falling back to the default.

    Args:
        value: Anything read from profile.json, config, an Excel cell or a
            widget's item data.

    Returns:
        One of :data:`LEAD_MODES`. Unknown values, ``None``, booleans and
        empty strings all return :data:`DEFAULT_LEAD_MODE`.
    """
    if isinstance(value, str):
        candidate = value.strip().lower()
        if candidate in LEAD_MODES:
            return candidate
    return DEFAULT_LEAD_MODE


def is_valid(value: Any) -> bool:
    """True when *value* is one of the known modes, spelled exactly.

    Used by the Excel importer to complain about a bad cell instead of
    silently normalising it away.

    Args:
        value: Raw value to check.
    """
    return isinstance(value, str) and value.strip().lower() in LEAD_MODES


def from_profile(profile_data: Dict[str, Any]) -> str:
    """Return the lead mode of a loaded profile dict.

    Args:
        profile_data: The dict returned by ``ProfileManager.load_profile``.

    Returns:
        The profile's mode, or the default when the key is absent.
    """
    campaign = profile_data.get("campaign") or {}
    return normalize(campaign.get("lead_mode"))


def is_email_only(mode: Any) -> bool:
    """True when *mode* is the plain-mailing mode."""
    return normalize(mode) == LEAD_MODE_EMAIL_ONLY


def requires_website(mode: Any) -> bool:
    """True when a company needs a website to enter a campaign."""
    return not is_email_only(mode)


def allows_ki_text(mode: Any) -> bool:
    """True when the Gemini paragraph may be generated.

    There is no separate KI switch: the mode is the only control, and it
    turns personalisation off silently. Nothing could be generated anyway for
    a company with no website - the generator crawls the site.
    """
    return not is_email_only(mode)


def allows_contact_forms(mode: Any) -> bool:
    """True when contact-form submission is available.

    A contact form is a page on the company's website, so it is unavailable
    exactly when the website requirement is.
    """
    return not is_email_only(mode)
