#!/usr/bin/env python3
"""Does an address's domain accept mail at all — asked before spending a send.

A dead domain costs a hard bounce, and on the one SES account shared by every
profile the bounce rate decides whether anybody can send (5 % puts the account
under review). This is the free half of list hygiene: it needs one DNS query
and catches expired domains and typos. Whether the mailbox exists on a live
domain is not something DNS can say.

The verdict leans towards sending. "Dead" is reported only on a definite answer
from DNS; a timeout or a broken resolver says nothing about the domain, and
throwing away leads because the local network hiccuped would be worse than the
occasional bounce.
"""

from __future__ import annotations

import logging
import threading
from typing import Any, Optional

logger = logging.getLogger(__name__)

#: Seconds one lookup may take in all. The send loop waits for it.
_DNS_LIFETIME = 3.0

_cache: dict[str, bool] = {}
_cache_lock = threading.Lock()
_resolver: Any = None


def clear_cache() -> None:
    """Forget every verdict and the resolver."""
    global _resolver
    with _cache_lock:
        _cache.clear()
        _resolver = None


def _make_resolver() -> Optional[Any]:
    """Build a resolver from the system's DNS settings.

    Returns:
        A resolver, or None when there is none to be had: no DNS configured,
        or dnspython missing on a machine that has not run ``update.bat``.
    """
    try:
        import dns.resolver

        resolver = dns.resolver.Resolver()
        resolver.lifetime = _DNS_LIFETIME
        return resolver
    except Exception as exc:
        logger.warning(f"Domain check off, no DNS resolver available: {exc}")
        return None


def _accepts_mail(resolver: Any, domain: str) -> Optional[bool]:
    """Ask DNS whether *domain* accepts mail.

    A domain with no MX still receives mail at its address record (RFC 5321
    §5.1), while a null MX, ``0 .``, says outright that it never does (RFC 7505).

    Args:
        resolver: A ``dns.resolver.Resolver``.
        domain: The domain part of an address.

    Returns:
        True or False on a definite answer, None when DNS gave none.
    """
    import dns.exception
    import dns.resolver

    try:
        answer = resolver.resolve(domain, "MX")
        return any(str(record.exchange) != "." for record in answer)
    except dns.resolver.NXDOMAIN:
        return False
    except dns.resolver.NoAnswer:
        pass
    except dns.exception.DNSException as exc:
        logger.debug(f"MX lookup for {domain} gave no answer: {exc}")
        return None

    for record_type in ("A", "AAAA"):
        try:
            resolver.resolve(domain, record_type)
            return True
        except dns.resolver.NoAnswer:
            continue
        except dns.resolver.NXDOMAIN:
            return False
        except dns.exception.DNSException as exc:
            logger.debug(f"{record_type} lookup for {domain} gave no answer: {exc}")
            return None
    return False


def domain_accepts_mail(address: str) -> bool:
    """Tell whether mail to *address* has a server to go to.

    Args:
        address: An e-mail address. One without a domain is not this check's
            business and passes; composing the mail refuses it.

    Returns:
        False only when DNS definitely says the domain takes no mail. A definite
        answer is kept for the life of the process; an inconclusive one is not,
        so the next firm on that domain asks again.
    """
    global _resolver
    domain = (address or "").rsplit("@", 1)[-1].strip().rstrip(".").lower()
    if "@" not in (address or "") or not domain:
        return True

    with _cache_lock:
        known = _cache.get(domain)
        if known is not None:
            return known
        if _resolver is None:
            _resolver = _make_resolver()
        resolver = _resolver
    if resolver is None:
        return True

    verdict = _accepts_mail(resolver, domain)
    if verdict is None:
        return True
    with _cache_lock:
        _cache[domain] = verdict
    return verdict
