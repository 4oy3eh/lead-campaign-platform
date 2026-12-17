#!/usr/bin/env python3
"""Decide whether an Impressum-derived company name may replace the stored one.

`companies.name` is what a campaign addresses: it fills the DIN 5008 recipient
block, names the PDF attachment, and becomes ``Team {firma}`` when a company
has no CEO. Overwriting it wrongly means posting letters to the wrong company,
so every gate here is a veto and the default answer is "leave it alone".

Why the gates are what they are — measured against the live database and by
running the model over real pages:

* ``autohaus-lindemeyer.example`` (firm renamed here) → "Lindemeyer GmbH" while the
  row said "Mercedes-Benz": the case this exists for.
* ``vertretung.allianz.de`` → "Allianz Privatkunden", but those 164 rows are
  96 *different* agencies; ``edeka.de`` → "EDEKA ZENTRALE Stiftung & Co. KG",
  but those rows are independent merchants. Both are caught by the
  single-owner gate applied in SQL, and again by the address gate here.
* ``rossmann.de`` → "Client Challenge": the model read a bot-protection
  interstitial and returned its title. That is what the junk list is for.

Pure logic — no Qt, no DB, no network — matching the contract of the other
shared enrichment helpers.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Optional

from enrichment.redirect_cache import RedirectCache

# Legal forms that mark a string as an actual company rather than a brand.
# Matching one is the primary evidence that the model read the Diensteanbieter
# line and not a headline.
_LEGAL_FORM_RE = re.compile(
    r"\b(?:gmbh|mbh|ag|kg|kgaa|ohg|gbr|ug|se|ek|ev|partg|mbb|ltd|limited"
    r"|b\.?v\.?|s\.?a\.?|s\.?r\.?l\.?|inc|llc)\b"
    r"|e\.\s?k\.|e\.\s?v\.|&\s*co\.",
    re.IGNORECASE,
)

# Titles of bot walls, error pages and cookie banners. A page that yields one
# of these was never an Impressum, so nothing it produced can be trusted.
_JUNK_RE = re.compile(
    r"client\s*challenge|just\s*a\s*moment|attention\s*required|checking\s+your"
    r"|access\s*denied|zugriff\s*verweigert|forbidden|not\s*found|bad\s*gateway"
    r"|service\s*unavailable|bot\s*verification|cloudflare|captcha"
    r"|enable\s*javascript|javascript\s*aktivieren|wartungsarbeiten"
    r"|\b40[0-9]\b|\b50[0-9]\b",
    re.IGNORECASE,
)

# Navigation labels and placeholders the model may grab when the page has no
# usable provider line.
_GENERIC_NAMES = frozenset({
    "impressum", "imprint", "startseite", "home", "homepage", "willkommen",
    "welcome", "kontakt", "contact", "datenschutz", "privacy", "unbekannt",
    "unknown", "unavailable", "n/a", "na", "none", "null", "firma", "company",
    "test", "beispiel", "example", "muster", "musterfirma",
})

_URLISH_RE = re.compile(r"https?://|www\.|\S+@\S+\.\S+", re.IGNORECASE)
_LETTER_RE = re.compile(r"[^\W\d_]", re.UNICODE)

_MIN_LEN = 3
_MAX_LEN = 120

#: Words carrying no identity, ignored when comparing a name to a domain.
_STOPWORDS = frozenset({
    "und", "and", "der", "die", "das", "the", "von", "van", "für", "fur",
    "gmbh", "mbh", "ag", "kg", "kgaa", "ohg", "gbr", "ug", "se", "co",
    "ek", "ev", "ltd", "limited", "inc", "llc", "partg", "mbb",
    "haftungsbeschraenkt", "haftungsbeschränkt",
})


@dataclass(frozen=True)
class NameDecision:
    """Outcome of judging one candidate name.

    Attributes:
        accept: True when the stored name should be replaced.
        name: The cleaned name to write; empty when rejected.
        reason: Machine-readable code, logged and journalled so a run can be
            audited afterwards (``ok:legal_form``, ``junk``, ``no_upgrade`` …).
    """

    accept: bool
    name: str
    reason: str


def normalize_company_name(value: object) -> str:
    """Collapse a raw model answer to a single trimmed line.

    Args:
        value: Whatever the model put in the name field.

    Returns:
        The cleaned string, or "" when *value* is not usable text.
    """
    if not isinstance(value, str):
        return ""
    # Impressum lines often arrive with the address glued on after a newline.
    text = value.replace("\r", "\n").split("\n")[0]
    return " ".join(text.split()).strip(" ,;:-–—·|")


def has_legal_form(name: str) -> bool:
    """Return True when *name* carries a company legal form.

    Args:
        name: A company name.
    """
    return bool(name) and bool(_LEGAL_FORM_RE.search(name))


def is_junk_name(name: str) -> bool:
    """Return True when *name* came from an error page, bot wall or menu.

    Args:
        name: A cleaned candidate name.
    """
    if not name:
        return True
    lowered = name.lower().strip(" .!")
    if lowered in _GENERIC_NAMES:
        return True
    if _JUNK_RE.search(name):
        return True
    if _URLISH_RE.search(name):
        return True
    return not _LETTER_RE.search(name)


def _tokens(name: str) -> set[str]:
    """Return the identity-bearing lowercase tokens of *name*.

    Args:
        name: A company name.
    """
    raw = re.split(r"[^0-9A-Za-zÄÖÜäöüß]+", name.lower())
    return {t for t in raw if len(t) >= 4 and t not in _STOPWORDS}


def is_name_upgrade(
    current: str, proposed: str, *, require_legal_form: bool = True
) -> bool:
    """Return True when *proposed* is a better company name than *current*.

    The rule agreed for this feature: only replace a name that carries no legal
    form with one that does. A name that already looks like a company is left
    alone, which keeps the model from trimming "Autohaus Lindemeyer GmbH" down to
    "Lindemeyer GmbH".

    *require_legal_form* turns that rule off — for callers where there is no
    stored name to protect, because the row does not exist yet. The e-mail lead
    import is the one such caller: it knows nothing but an address, so
    "Malerbetrieb Klaus Bauer" is not a risky replacement but the only name the
    lead will ever have. Every other veto still applies.

    Args:
        current: The name stored in the database.
        proposed: The cleaned candidate from the Impressum.
        require_legal_form: Keep the legal-form upgrade rule. Pass False only
            when *current* carries no name worth protecting.
    """
    if not proposed or is_junk_name(proposed):
        return False
    if not require_legal_form:
        return _fold(current or "") != _fold(proposed)
    if not has_legal_form(proposed):
        return False
    if has_legal_form(current or ""):
        return False
    return _fold(current or "") != _fold(proposed)


def _fold(name: str) -> str:
    """Return *name* reduced to comparable letters and digits.

    Args:
        name: Any name.
    """
    return re.sub(r"[^0-9a-zäöüß]", "", name.lower())


def _same_domain(left: str, right: str) -> bool:
    """Return True when two URLs share a registrable-ish domain.

    Reuses :meth:`RedirectCache._domain`, which already strips scheme, ``www.``
    and path for the redirect deduplication.

    Args:
        left: First URL.
        right: Second URL.
    """
    if not left or not right:
        return True  # nothing to contradict
    return RedirectCache._domain(left) == RedirectCache._domain(right)


def decide_company_name(
    candidate: object,
    *,
    current_name: str,
    website: str = "",
    impressum_url: str = "",
    final_url: str = "",
    cross_domain: bool = False,
    impressum_offsite: Optional[bool] = None,
    company_plz: str = "",
    impressum_plz: str = "",
    is_branch: bool = False,
    require_legal_form: bool = True,
) -> NameDecision:
    """Judge one candidate name against every safety gate.

    Gates, in order — each one is a veto:

    1. **Content** — the value must be a plausible company name and not a bot
       wall, error page or menu label.
    2. **Attribution** — the Impressum must belong to the site being enriched.
       A local site linking to its franchisor's Impressum is exactly how the
       parent company's name would otherwise leak in.
    3. **Address** — when both the stored and the Impressum postcode are known
       and differ, the page describes a different location. This is what stops
       "EDEKA ZENTRALE, Hamburg" landing on a merchant in Essen even where only
       one company sits on the site.
    4. **Branch flag** — the model's own signal that it read a group HQ.
    5. **Upgrade** — only a name lacking a legal form is replaced, unless
       *require_legal_form* is off (see :func:`is_name_upgrade`).

    The "exactly one company on this website" gate is deliberately *not* here:
    it is enforced inside the UPDATE statement so no caller can bypass it.

    Args:
        candidate: Raw name from the model.
        current_name: Name currently stored for the company.
        website: The company's stored website.
        impressum_url: URL the Impressum was read from.
        final_url: Post-redirect URL of the homepage.
        cross_domain: True when the homepage redirected to another domain.
        impressum_offsite: Overrides gate 2's own host comparison. The default
            (None) compares hosts, which is right when the row may belong to a
            company that does not own the site — a franchise page linking to its
            franchisor. A caller that knows who owns the domain (the e-mail lead
            import: the address itself proves it) passes the verdict it wants,
            typically a comparison of registrable domains, so that
            ``shop.muster.de`` and ``muster.de`` count as one site.
        company_plz: Postcode stored for the company.
        impressum_plz: Postcode read from the Impressum.
        is_branch: The model flagged the Impressum as a parent/chain entity.
        require_legal_form: Keep gate 5 as written. False accepts any plausible
            name, which is right only when the company has no stored name to
            lose (the e-mail lead import, which creates the row from scratch).

    Returns:
        A :class:`NameDecision`.
    """
    name = normalize_company_name(candidate)
    if not name:
        return NameDecision(False, "", "empty")
    if len(name) < _MIN_LEN:
        return NameDecision(False, "", "too_short")
    if len(name) > _MAX_LEN:
        return NameDecision(False, "", "too_long")
    if is_junk_name(name):
        return NameDecision(False, "", "junk")

    if cross_domain:
        return NameDecision(False, "", "redirect_offsite")
    offsite = (
        impressum_offsite if impressum_offsite is not None
        else not _same_domain(impressum_url, final_url or website)
    )
    if offsite:
        return NameDecision(False, "", "impressum_offsite")

    if company_plz and impressum_plz and company_plz.strip() != impressum_plz.strip():
        return NameDecision(False, "", "plz_mismatch")

    if is_branch:
        return NameDecision(False, "", "branch_entity")

    if not is_name_upgrade(
        current_name, name, require_legal_form=require_legal_form
    ):
        return NameDecision(False, "", "no_upgrade")

    # Reasons are read back from the rename journal, so they must say which
    # gate let the name through — "legal_form" would be a lie for a name that
    # only passed because there was no stored name to protect.
    reason = "ok:legal_form" if has_legal_form(name) else "ok:no_previous_name"
    if website and _tokens(name) & _tokens(RedirectCache._domain(website).replace(".", " ")):
        reason = "ok:domain_match"
    return NameDecision(True, name, reason)


def website_variants(website: str) -> list[str]:
    """Return the URL spellings that denote the same site.

    ``https://x.de`` and ``http://www.x.de/`` are the same website but different
    strings, and the database stores whichever the source happened to use.

    Args:
        website: Any stored website value.

    Returns:
        Distinct URL strings, always including *website* itself.
    """
    domain = RedirectCache._domain(website or "")
    if not domain:
        return [website] if website else []
    variants = {
        f"{scheme}{host}{suffix}"
        for scheme in ("http://", "https://")
        for host in (domain, f"www.{domain}")
        for suffix in ("", "/")
    }
    if website:
        variants.add(website)
    return sorted(variants)


def parse_name_candidate(impressum: object) -> tuple[Optional[str], bool]:
    """Pull the raw name fields out of a parsed impressum response.

    Kept separate from :func:`~enrichment.result_mapping.impressum_to_result`
    on purpose: that function's return value is written with
    ``UPDATE … WHERE website = %s``, which broadcasts to every company sharing
    the site. The name must never travel that path.

    Args:
        impressum: The ``impressum`` object from the model's JSON.

    Returns:
        Tuple ``(raw_name, is_branch)``; ``(None, False)`` when absent.
    """
    if not isinstance(impressum, dict):
        return None, False
    raw = impressum.get("company_name")
    is_branch = bool(impressum.get("company_name_is_branch"))
    return (raw if isinstance(raw, str) else None), is_branch
