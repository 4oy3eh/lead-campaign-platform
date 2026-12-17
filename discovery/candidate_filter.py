#!/usr/bin/env python3
"""Deterministic candidate filtering for the discovery pipeline.

Everything the LLM returns is treated as unverified. This module turns that
raw list into companies worth storing, without asking the model anything:

  1. normalise each URL to its registrable domain (``publicsuffix`` via
     ``tldextract``, offline snapshot);
  2. drop aggregators / directories / social networks (``denylist.json``);
  3. drop duplicates — inside the batch and against domains already accepted;
  4. drop URLs that do not answer over HTTP.

Steps 1–3 are pure functions; step 4 does network I/O and is parallelised.
"""
from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from typing import Callable, Iterable, Optional

from shared.paths import get_resource_path
from shared.concurrency import iter_completed_windowed
from shared.http_fetcher import FetchFailure, fetch_with_diagnostics

logger = logging.getLogger(__name__)

# Rejection reasons stored in discovery_candidates.status.
STATUS_SAVED = "saved"
STATUS_EXISTING = "existing"
STATUS_DEAD_URL = "dead_url"
STATUS_DENYLISTED = "denylisted"
STATUS_DUPLICATE = "duplicate"
# Survived every filter, but the batch was already full at X.
STATUS_OVERFLOW = "overflow"

# Statuses whose companies are junk by construction — the review UI offers a
# hard delete only for these (plus post-enrichment empties, decided in the UI).
REJECTED_STATUSES = frozenset({STATUS_DEAD_URL, STATUS_DENYLISTED, STATUS_DUPLICATE})

_denylist_cache: Optional[frozenset[str]] = None
_extractor = None
_extractor_missing = False

# Fallback multi-label public suffixes, used only when tldextract is absent.
# Deployment (update.bat) is a plain `git reset --hard` with no pip step, so a
# machine that has not had its dependencies refreshed must still produce
# CORRECT domains — never "https://co.uk" — even if dedup gets slightly less
# precise on exotic suffixes. Covers the suffixes that actually occur in
# European/global B2B lead data.
_FALLBACK_MULTI_SUFFIXES = frozenset({
    "co.uk", "org.uk", "me.uk", "ltd.uk", "plc.uk", "net.uk", "sch.uk", "ac.uk",
    "gov.uk", "co.at", "or.at", "ac.at", "gv.at", "priv.at",
    "com.au", "net.au", "org.au", "edu.au", "gov.au", "asn.au", "id.au",
    "co.nz", "net.nz", "org.nz", "co.za", "org.za", "web.za",
    "co.jp", "or.jp", "ne.jp", "ac.jp", "go.jp", "com.cn", "net.cn", "org.cn",
    "com.br", "net.br", "org.br", "com.mx", "com.ar", "com.tr", "com.pl",
    "com.ua", "com.ru", "com.sg", "com.hk", "com.my", "com.tw", "com.ph",
    "co.il", "co.kr", "co.in", "net.in", "org.in", "co.id", "com.es",
    "com.pt", "com.gr", "com.cy", "com.mt", "com.hr", "com.ee", "com.lv",
})


@dataclass
class Candidate:
    """One supplier candidate as it moves through the pipeline.

    Attributes:
        name: Company name as returned by the model.
        url: URL as returned by the model (before normalisation).
        domain: Registrable domain, lower-case, no scheme and no ``www.``.
            Empty when the URL could not be parsed.
        status: One of the ``STATUS_*`` constants.
        reject_reason: Human-readable cause when ``status`` is a rejection.
        http_status: HTTP status observed during the liveness check, 0 if none.
        final_url: URL after redirects, when the fetch succeeded.
        company_id: Set once the candidate is written to / matched in the DB.
    """

    name: str
    url: str
    domain: str = ""
    status: str = STATUS_SAVED
    reject_reason: Optional[str] = None
    http_status: int = 0
    final_url: str = ""
    company_id: Optional[int] = None

    @property
    def canonical_url(self) -> str:
        """Homepage URL to store in ``companies.website``."""
        return f"https://{self.domain}" if self.domain else self.url

    def to_row(self) -> dict:
        """Return the dict shape expected by ``save_discovery_candidate``."""
        return {
            "company_id": self.company_id,
            "name": self.name,
            "url": self.url,
            "domain": self.domain,
            "status": self.status,
            "reject_reason": self.reject_reason,
            "http_status": self.http_status or None,
            "final_url": self.final_url or None,
        }


@dataclass
class FilterStats:
    """Counters describing what a filtering pass discarded.

    Attributes:
        unparsable: URLs with no extractable registrable domain.
        denylisted: Candidates on the aggregator/directory denylist.
        duplicates: Candidates sharing a domain with an earlier one.
        dead: Candidates whose homepage did not answer.
        accepted: Candidates that survived every check.
    """

    unparsable: int = 0
    denylisted: int = 0
    duplicates: int = 0
    dead: int = 0
    accepted: int = 0
    dead_details: list[str] = field(default_factory=list)


def _get_extractor():
    """Return a process-wide ``tldextract`` instance pinned to its bundled PSL.

    ``suffix_list_urls=()`` is mandatory here: with the default settings
    tldextract fetches the public suffix list over the network on first use,
    which would make a packaged or offline desktop app fail.

    Returns:
        The extractor, or None when ``tldextract`` is not installed — the
        caller then falls back to :func:`_fallback_registrable_domain`.
    """
    global _extractor, _extractor_missing
    if _extractor is None and not _extractor_missing:
        try:
            import tldextract
        except ImportError:
            _extractor_missing = True
            logger.warning(
                "tldextract is not installed — discovery falls back to a small "
                "built-in suffix list. Domains stay correct; dedup is slightly "
                "less precise on exotic suffixes. Fix with: pip install tldextract"
            )
            return None
        _extractor = tldextract.TLDExtract(suffix_list_urls=())
    return _extractor


def _host_from_url(url: str) -> str:
    """Extract the bare lower-case host from *url*.

    Args:
        url: URL with or without a scheme.

    Returns:
        Host without credentials, port or trailing dot; empty when absent.
    """
    from urllib.parse import urlsplit

    raw = url if "://" in url else "https://" + url
    try:
        host = urlsplit(raw).hostname or ""
    except ValueError:
        return ""
    return host.strip(".").lower()


def _fallback_registrable_domain(host: str) -> str:
    """Derive a registrable domain without the public suffix list.

    Takes the last two labels, or three when the last two form a known
    multi-label suffix. Correctness first: a host that yields only a bare
    suffix (``co.uk``) returns ``''`` rather than a domain that does not exist.

    Args:
        host: Bare host name, lower-case.

    Returns:
        Registrable domain, or an empty string when none can be derived.
    """
    labels = [label for label in host.split(".") if label]
    if len(labels) < 2:
        return ""
    last_two = ".".join(labels[-2:])
    if last_two in _FALLBACK_MULTI_SUFFIXES:
        return ".".join(labels[-3:]) if len(labels) >= 3 else ""
    return last_two


def normalize_domain(url: str) -> str:
    """Return the registrable domain of *url*, or ``''`` when it has none.

    Strips scheme, credentials, port, path, ``www.`` and case. With
    ``tldextract`` installed the public suffix list resolves multi-label
    suffixes exactly (``shop.example.co.uk`` → ``example.co.uk``); without it a
    built-in suffix list covers the common cases.

    Args:
        url: Any URL or bare host string.

    Returns:
        Lower-case registrable domain, or an empty string when *url* has no
        registrable part (IP address, ``localhost``, malformed input).
    """
    if not url or not isinstance(url, str):
        return ""
    raw = url.strip()
    if not raw:
        return ""

    extractor = _get_extractor()
    if extractor is None:
        host = _host_from_url(raw)
        # An all-numeric last label means an IPv4 address, never a domain.
        if not host or host.split(".")[-1].isdigit():
            return ""
        return _fallback_registrable_domain(host)

    if "://" not in raw:
        raw = "https://" + raw
    try:
        parts = extractor(raw)
    except Exception as exc:
        logger.warning(f"Could not parse domain from {url!r}: {exc}")
        return ""
    if not parts.domain or not parts.suffix:
        return ""
    return f"{parts.domain}.{parts.suffix}".lower()


def load_denylist() -> frozenset[str]:
    """Load and cache the aggregator/directory denylist.

    Returns:
        Registrable domains that must never be stored as a supplier. Empty
        when the file is missing or malformed — discovery still works, it just
        loses one filtering layer, which is logged.
    """
    global _denylist_cache
    if _denylist_cache is not None:
        return _denylist_cache
    try:
        path = get_resource_path("discovery/denylist.json")
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
        domains = {str(d).strip().lower() for d in data.get("domains", []) if d}
        _denylist_cache = frozenset(domains)
        logger.info(f"Loaded {len(_denylist_cache)} denylisted domains")
    except Exception as exc:
        logger.error(f"Could not load discovery denylist: {exc} — continuing without it")
        _denylist_cache = frozenset()
    return _denylist_cache


def is_denylisted(domain: str, denylist: Optional[frozenset[str]] = None) -> bool:
    """Return True when *domain* is a known aggregator, directory or portal.

    Args:
        domain: Registrable domain from :func:`normalize_domain`.
        denylist: Optional explicit denylist; defaults to :func:`load_denylist`.
    """
    if not domain:
        return False
    return domain in (denylist if denylist is not None else load_denylist())


def prefilter(
    raw_candidates: Iterable[dict],
    seen_domains: set[str],
    stats: FilterStats,
) -> list[Candidate]:
    """Normalise, denylist-check and dedup raw model output.

    No network access — this runs before the (expensive) liveness check so
    nothing is fetched that would be discarded anyway. *seen_domains* is
    mutated so a top-up round cannot re-introduce a domain from round one.

    Args:
        raw_candidates: Dicts with ``name`` and ``url`` keys, as parsed from
            the model's JSON.
        seen_domains: Domains already accepted or rejected; updated in place.
        stats: Counters, updated in place.

    Returns:
        Candidates that still need a liveness check, in input order.
    """
    denylist = load_denylist()
    survivors: list[Candidate] = []

    for raw in raw_candidates:
        name = str(raw.get("name") or "").strip()
        url = str(raw.get("url") or "").strip()
        if not name or not url:
            stats.unparsable += 1
            continue

        domain = normalize_domain(url)
        if not domain:
            stats.unparsable += 1
            continue

        if domain in seen_domains:
            stats.duplicates += 1
            continue
        seen_domains.add(domain)

        if is_denylisted(domain, denylist):
            stats.denylisted += 1
            survivors.append(Candidate(
                name=name, url=url, domain=domain,
                status=STATUS_DENYLISTED,
                reject_reason="aggregator or directory, not a supplier homepage",
            ))
            continue

        survivors.append(Candidate(name=name, url=url, domain=domain))

    return survivors


def check_liveness(
    candidates: list[Candidate],
    stats: FilterStats,
    timeout: int = 15,
    parallel: int = 8,
    is_stopped: Optional[Callable[[], bool]] = None,
    on_progress: Optional[Callable[[int, int], None]] = None,
) -> None:
    """Fetch every pending candidate's homepage and mark the dead ones.

    Uses ``shared.http_fetcher``, so WAF-protected sites (Cloudflare and
    friends) are retried with browser headers and a Chrome TLS fingerprint
    before being called dead — without that, a large share of perfectly real
    companies would be discarded here.

    Candidates already carrying a rejection status are left untouched.

    Args:
        candidates: Candidates to check; mutated in place.
        stats: Counters, updated in place.
        timeout: Per-request timeout in seconds.
        parallel: Concurrent fetches.
        is_stopped: Polled between results; stops the pass when it returns True.
        on_progress: Called as ``(done, total)`` after each result.
    """
    from concurrent.futures import ThreadPoolExecutor

    pending = [c for c in candidates if c.status == STATUS_SAVED]
    total = len(pending)
    if not total:
        return

    done = 0
    with ThreadPoolExecutor(max_workers=max(1, parallel)) as pool:
        futures = iter_completed_windowed(
            pool,
            pending,
            lambda cand: pool.submit(_probe, cand, timeout),
            window=max(1, parallel) * 2,
        )
        for future in futures:
            try:
                candidate, result = future.result()
            except Exception as exc:  # a probe must never kill the run
                logger.warning(f"Liveness probe crashed: {exc}")
                done += 1
                continue

            if isinstance(result, FetchFailure):
                candidate.status = STATUS_DEAD_URL
                candidate.http_status = result.http_status
                candidate.reject_reason = result.detail or result.kind
                stats.dead += 1
                stats.dead_details.append(f"{candidate.domain}: {result.kind}")
            else:
                candidate.http_status = 200
                candidate.final_url = result.final_url
                stats.accepted += 1

            done += 1
            if on_progress is not None:
                on_progress(done, total)
            if is_stopped is not None and is_stopped():
                logger.info("Liveness check stopped by user")
                break


def _probe(candidate: Candidate, timeout: int):
    """Fetch one candidate's homepage.

    Args:
        candidate: Candidate to probe.
        timeout: Per-request timeout in seconds.

    Returns:
        Tuple ``(candidate, FetchResult | FetchFailure)``.
    """
    return candidate, fetch_with_diagnostics(candidate.canonical_url, timeout=timeout)
