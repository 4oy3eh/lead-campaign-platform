"""Organisation-identity keys for campaign deduplication.

Many German Verbände run a Zentrale plus one branch per Bundesland. The
branches share a name and differ only by a suffix ("… Landesverband Bayern",
"… Bezirksverband NRW"), while each has its own website and its own mailbox —
so hostname- or email-equality alone never recognises them as one organisation.

This module turns a company row into the keys that do recognise them:

- :func:`registered_domain` — collapses ``berlin.jugendverband.example`` and ``jugendverband.example``.
- :func:`email_domain` — collapses two mailboxes at the same organisation.
- :func:`is_freemail` — tells a provider mailbox from a company one.
- :func:`name_core` — strips the branch marker and the region token, leaving
  the part of the name that identifies the organisation itself.

Why not "the first N words match", which is the rule users tend to ask for:
German association names have formulaic prefixes and carry their identity in
the tail. Measured over a real 9.5k-row Verband export, grouping by the first
three words puts 205 unrelated medical societies into one group — ``Deutsche
Gesellschaft für Musterkunde``, ``… für Beispielkunde``, ``… für Probekunde`` and
202 more. Raising N trades false merges for missed branches but never
separates the two cases, because "same prefix, different organisation" and
"same organisation, different Land" have identical prefix-overlap profiles.
Keying on the *suffix* the branches actually differ by separates them cleanly.
:func:`word_prefix` still implements the N-word key, but it is only ever used
by the review dialog, never as a silent filter.

Deliberately dependency-free (no Qt, no DB, no ``enrichment`` imports) so the
heuristic can be unit-tested on its own and so the filter engine only ever
handles hashes of these strings, never the strings themselves.
"""
from __future__ import annotations

import re
from urllib.parse import urlparse

#: Public suffixes that consume two labels, so the registered domain needs
#: three. Only the ones plausible in a German B2B dataset — an exhaustive
#: public-suffix list would be a dependency for no measurable gain here.
_TWO_LABEL_SUFFIXES = frozenset({
    "co.uk", "org.uk", "ac.uk", "gov.uk", "me.uk",
    "com.au", "net.au", "org.au",
    "co.at", "or.at", "ac.at",
    "co.nz", "com.br", "co.jp", "com.pl", "com.tr",
})

#: Hosts that many unrelated organisations share. Two Verbände on
#: ``wordpress.com`` are not one organisation, so these never produce a key.
#: Rows such as ``verein.wordpress.com`` occur in the production export.
_SHARED_WEB_HOSTS = frozenset({
    "wordpress.com", "wix.com", "wixsite.com", "jimdo.com", "jimdofree.com",
    "jimdosite.com", "blogspot.com", "blogspot.de", "sites.google.com",
    "google.com", "beepworld.de", "npage.de", "de.tl", "webnode.com",
    "webnode.de", "squarespace.com", "weebly.com", "tumblr.com",
    "1und1.de", "strato.de", "wordpress.org", "github.io", "myblog.de",
    "site123.me", "myshopify.com", "business.site",
    # Private homepages (``name.homepage.t-online.de``); t-online.de is a
    # freemail provider too (_FREEMAIL_DOMAINS).
    "t-online.de",
})

#: Shared hosts where the path names the site, and how many of its segments:
#: ``sites.google.com/view/<name>``.
_PATH_SITES = {"sites.google.com": 2}

#: Freemail providers. Without this, email-domain grouping would merge every
#: organisation using a t-online.de address into a single "organisation" —
#: 59 unrelated rows in the production export, 19 more on web.de.
#:
#: The e-mail lead import (:mod:`shared.email_leads`) reads the same set
#: through :func:`is_freemail`: a private mailbox carries no company website,
#: so ``info.beispiel@gmx.de`` can never be turned into a lead. One curated list serves
#: both — a second copy would drift.
_FREEMAIL_DOMAINS = frozenset({
    "t-online.de", "web.de", "gmx.de", "gmx.net", "gmx.at", "gmx.ch",
    "gmx.com", "gmail.com", "googlemail.com", "outlook.com", "outlook.de",
    "hotmail.com", "hotmail.de", "hotmail.co.uk", "live.com", "live.de",
    "msn.com", "yahoo.com", "yahoo.de", "ymail.com",
    "aol.com", "aol.de", "mail.de", "mail.ru", "yandex.ru", "yandex.com",
    "posteo.de", "freenet.de", "arcor.de", "online.de", "gmx.li",
    "icloud.com", "me.com", "mac.com", "protonmail.com", "protonmail.ch",
    "proton.me", "pm.me", "tutanota.com", "tuta.io", "mailbox.org",
    "email.de", "unitybox.de", "vodafone.de", "kabelmail.de", "t-online.com",
    "1und1.de", "o2online.de", "gmx-topmail.de", "firemail.de", "zoho.com",
})

#: Words that introduce a branch of a larger organisation. Everything from the
#: first of these onward is dropped, which is what makes "DGH Landesverband
#: Bayern" and "DGH Kreisverband Segeberg" collapse to "deutsches grünes hilfswerk".
#: Primary tuning surface — extend as real misses show up.
_BRANCH_MARKERS = (
    "landesverbände", "landesverband", "landesgruppe", "landesstelle",
    "landesvertretung", "landesausschuss", "landesgeschäftsstelle",
    "bezirksverein", "bezirksverband", "bezirksgruppe", "bezirk",
    "kreisverband", "kreisgruppe", "regionalverband", "regionsverband",
    "regionalgruppe", "regionalbüro", "regionalstelle", "ortsverband",
    "ortsgruppe", "hauptgeschäftsstelle", "geschäftsstelle", "hauptverwaltung",
    "zentrale", "büro", "diözesanverband", "diözesan", "erzdiözese", "bistum",
    "fachverband", "sektion", "niederlassung", "verbindungsstelle",
    "repräsentanz", "landes",
)

#: Region tokens that distinguish sibling branches. Removed after the branch
#: marker cut so that "… Landesverband Bayern" and "… Landesverband Hessen"
#: reduce to the same core even when the marker itself was absent.
#: City names are deliberately NOT included — stripping them would merge
#: independent local societies that merely share a national naming pattern.
_REGION_TOKENS = (
    "baden-württemberg", "baden württemberg", "baden-wuerttemberg",
    "mecklenburg-vorpommern", "mecklenburg vorpommern",
    "nordrhein-westfalen", "nordrhein westfalen",
    "rheinland-pfalz", "rheinland pfalz",
    "schleswig-holstein", "schleswig holstein",
    "sachsen-anhalt", "sachsen anhalt",
    "westfalen-lippe", "westfalen lippe",
    "bayerischer", "bayerische", "bayerisches", "bayern",
    "sächsischer", "sächsische", "sachsen",
    "hessischer", "hessische", "hessen",
    "thüringen", "thüringer", "niedersachsen", "brandenburg", "saarland",
    "nrw", "berlin", "bremen", "hamburg", "rheinland", "westfalen", "baden",
    "pfalz", "franken", "schwaben", "nordbayern", "südbayern",
    "nordost", "nordwest", "südost", "südwest",
    "nord", "süd", "ost", "west", "mitte", "mittel",
)

#: Grammatical filler with no identifying power.
_STOPWORDS = frozenset({
    "im", "in", "der", "die", "das", "des", "den", "dem", "und", "für",
    "am", "an", "von", "zu", "zur", "zum", "auf", "bei", "de", "e", "v",
})

#: Shorter cores are generic leftovers ("verband", "bund") that would merge
#: unrelated organisations, so they produce no key at all.
_MIN_CORE_LENGTH = 8

_PARENTHETICAL_RE = re.compile(r"\(.*?\)")
_LEGAL_FORM_RE = re.compile(r"\be\.?\s*v\.?\b|\bk\.?d\.?ö\.?r\.?\b", re.IGNORECASE)
_NON_WORD_RE = re.compile(r"[^0-9a-zà-ÿäöüß]+")
_BRANCH_MARKER_RE = re.compile(
    r"\b(?:" + "|".join(_BRANCH_MARKERS) + r")\b", re.IGNORECASE
)
_REGION_TOKEN_RE = re.compile(
    r"\b(?:" + "|".join(_REGION_TOKENS) + r")\b", re.IGNORECASE
)


def hostname(website: str) -> str:
    """Return the lowercase host of *website* without a ``www.`` prefix.

    Args:
        website: Any stored website value, with or without a scheme.

    Returns:
        Bare hostname, or "" when *website* holds no host.
    """
    if not website:
        return ""
    raw = website.strip()
    if "://" not in raw:
        raw = "https://" + raw
    host = (urlparse(raw).hostname or "").lower()
    return host.removeprefix("www.")


def registered_domain(website: str) -> str:
    """Return the registrable domain of *website*, or "" if it identifies nothing.

    Collapses the per-Bundesland subdomains several Verbände use
    (``berlin.jugendverband.example`` and ``jugendverband.example`` are one organisation). Returns "" for
    shared hosting providers, where a common domain proves nothing about who
    owns the site.

    Args:
        website: Any stored website value.

    Returns:
        Registrable domain (e.g. ``jugendverband.example``), or "" when absent or shared.
    """
    host = hostname(website)
    if not host or host in _SHARED_WEB_HOSTS:
        return ""
    labels = host.split(".")
    if len(labels) < 2:
        return ""
    domain = ".".join(labels[-2:])
    if domain in _TWO_LABEL_SUFFIXES and len(labels) >= 3:
        domain = ".".join(labels[-3:])
    return "" if domain in _SHARED_WEB_HOSTS else domain


def same_site(url: str, *own_urls: str | None) -> bool:
    """Return True when *url* is a page of the site one of *own_urls* names.

    For a page an AI picked from a firm's homepage, before it is fetched,
    stored or submitted: a page can steer that answer to a stranger's site.
    Subdomains count as the firm's own (``kontakt.firma.example``). On a host
    many firms share, such as ``jimdofree.com``, only the same full host does.
    An umlaut domain is one site in both spellings.

    Args:
        url: The page, an ``http(s)`` URL or a bare host.
        own_urls: The firm's stored website and, when known, the URL its
            homepage redirects to. Empty values are skipped.

    Returns:
        False for another site, a scheme other than ``http(s)``, a backslash
        (a browser reads it as a slash, ``urlparse`` does not), and when
        *own_urls* names no site.
    """
    url = (url or "").strip()
    if not url or "\\" in url:
        return False
    if "://" in url and url.split("://", 1)[0].lower() not in ("http", "https"):
        return False
    site = _site(url)
    return bool(site) and any(site == _site(own) for own in own_urls if own)


def _site(website: str) -> str:
    """The registrable domain of *website* in ASCII, or its full host on a shared host.

    On a host whose path names the site (:data:`_PATH_SITES`) the host and
    those path segments, in lower case.
    """
    raw = website.strip()
    host = hostname(raw).rstrip(".")
    try:
        host = host.encode("idna").decode("ascii")
    except UnicodeError:  # a label that is empty or too long: compared as it is
        pass
    if host in _PATH_SITES:
        path = urlparse(raw if "://" in raw else "https://" + raw).path
        segments = [segment for segment in path.lower().split("/") if segment]
        return "/".join([host, *segments[:_PATH_SITES[host]]])
    return registered_domain(host) or host


def email_domain(email: str) -> str:
    """Return the domain of *email*, or "" if it identifies no organisation.

    Freemail providers return "" — two Verbände both reachable at t-online.de
    are not one organisation, and treating them as one would silently drop
    dozens of real leads.

    Args:
        email: Any stored email value.

    Returns:
        Lowercase mail domain, or "" when absent, malformed, or freemail.
    """
    if not email or "@" not in email:
        return ""
    domain = email.rsplit("@", 1)[1].strip().lower().rstrip(".")
    if not domain or "." not in domain:
        return ""
    return "" if domain in _FREEMAIL_DOMAINS else domain


def is_freemail(value: str) -> bool:
    """Return True when *value* names a freemail provider, not an organisation.

    Accepts either a bare domain or a full e-mail address, so callers holding
    one or the other do not each have to split it. Subdomains of a provider
    count too (``mail.gmx.de``): the provider owns the whole zone, and nobody
    runs a company website under it.

    Args:
        value: Domain (``gmx.de``) or e-mail address (``max.muster@gmx.de``).

    Returns:
        True when the domain belongs to a freemail provider.
    """
    domain = value.rsplit("@", 1)[-1].strip().lower().rstrip(".") if value else ""
    if not domain:
        return False
    if domain in _FREEMAIL_DOMAINS:
        return True
    return any(domain.endswith("." + provider) for provider in _FREEMAIL_DOMAINS)


def name_core(name: str) -> str:
    """Return the branch-independent core of an organisation *name*.

    Drops parenthetical abbreviations and the legal form, cuts everything from
    the first branch marker onward, removes region tokens and grammatical
    filler, and normalises whitespace. Two branches of one Verband produce the
    same core; two Verbände that merely share a name prefix do not.

    A marker at position 0 does not truncate — "Landesverband der Bäcker
    Bayern" would otherwise reduce to nothing, losing the group entirely.

    Args:
        name: Company name as stored in the database.

    Returns:
        Normalised core string, or "" when the result is too generic to be a
        safe grouping key (see ``_MIN_CORE_LENGTH``).
    """
    if not name:
        return ""
    text = _PARENTHETICAL_RE.sub(" ", name.lower())
    text = _LEGAL_FORM_RE.sub(" ", text)
    text = _NON_WORD_RE.sub(" ", text).strip()

    marker = _BRANCH_MARKER_RE.search(text)
    # A leading marker is part of the organisation's own name, not a branch
    # suffix, so only cut when identifying words precede it.
    if marker and marker.start() > 0:
        text = text[:marker.start()]

    text = _REGION_TOKEN_RE.sub(" ", text)
    words = [w for w in text.split() if w not in _STOPWORDS]
    core = " ".join(words)
    return core if len(core) >= _MIN_CORE_LENGTH else ""


def word_prefix(name: str, word_count: int) -> str:
    """Return the literal first *word_count* words of *name*.

    Implements the "first N words are identical" grouping users ask for. It is
    intentionally not wired into any automatic filter: on real data it merges
    large sets of unrelated organisations (see the module docstring). The
    review dialog uses it so the user can see exactly which groups a given N
    would produce before accepting any of them.

    Stopwords are deliberately kept, unlike :func:`name_core`. The rule being
    reproduced counts words as a reader would, and the filler is load-bearing
    for the failure it demonstrates: it is the shared ``Deutsche Gesellschaft
    für`` — filler included — that collects 205 unrelated societies at N=3.

    Args:
        name: Company name as stored in the database.
        word_count: How many leading words must match.

    Returns:
        Space-joined prefix, or "" when *name* has fewer than *word_count*
        words.
    """
    if not name or word_count <= 0:
        return ""
    text = _PARENTHETICAL_RE.sub(" ", name.lower())
    text = _LEGAL_FORM_RE.sub(" ", text)
    text = _NON_WORD_RE.sub(" ", text)
    words = text.split()
    if len(words) < word_count:
        return ""
    return " ".join(words[:word_count])
