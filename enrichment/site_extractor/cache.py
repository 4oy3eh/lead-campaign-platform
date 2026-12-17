#!/usr/bin/env python3
"""Persistence: keep each crawled site so the next run does not pay for it again.

Sits between :mod:`~enrichment.site_extractor.crawler` and the PostgreSQL
manager, and owns exactly two things the database should not: how a
:class:`~enrichment.site_extractor.models.CompactSiteDoc` becomes a string, and
when a stored one has gone stale. The table stores the document opaquely, so
its format can change without a migration.

Every failure here is survivable by design. A cache miss costs a crawl; a cache
write that fails costs a crawl next time. Neither is worth losing a document
that has already been fetched, so nothing in this module raises at the caller.
"""
from __future__ import annotations

import json
import logging
from dataclasses import asdict, fields
from datetime import datetime, timedelta, timezone

from enrichment.site_extractor.crawler import crawl
from enrichment.site_extractor.models import CompactSiteDoc, ExtractConfig

logger = logging.getLogger(__name__)

# Tuple fields serialise as JSON arrays and must come back as tuples, since
# CompactSiteDoc is frozen and compared by value.
_TUPLE_FIELDS = frozenset({"jsonld_types", "headings", "pages_used"})


def to_json(doc: CompactSiteDoc) -> str:
    """Serialise a document for storage.

    Args:
        doc: The document to store.

    Returns:
        Compact JSON. ``ensure_ascii`` is off so umlauts stay one character
        each rather than tripling in size — at one row per site across a
        1.2M-row corpus that is real storage.
    """
    return json.dumps(asdict(doc), ensure_ascii=False, separators=(",", ":"))


def from_json(payload: str) -> CompactSiteDoc | None:
    """Rebuild a document from storage.

    Unknown keys are dropped and missing ones default, so a row written by an
    older version of the extractor still loads instead of taking down the
    caller that read it.

    Args:
        payload: The stored JSON string.

    Returns:
        The document, or None when the payload is unusable.
    """
    if not payload:
        return None
    try:
        data = json.loads(payload)
    except (ValueError, TypeError) as exc:
        logger.warning(f"Discarding an unreadable cached document: {exc}")
        return None
    if not isinstance(data, dict) or not data.get("website"):
        logger.warning("Discarding a cached document with no website key")
        return None

    known = {f.name for f in fields(CompactSiteDoc)}
    kwargs = {
        key: tuple(value) if key in _TUPLE_FIELDS and isinstance(value, list) else value
        for key, value in data.items()
        if key in known
    }
    try:
        return CompactSiteDoc(**kwargs)
    except TypeError as exc:
        logger.warning(f"Discarding a cached document of the wrong shape: {exc}")
        return None


def load(db, website: str, config: ExtractConfig | None = None) -> CompactSiteDoc | None:
    """Return a fresh cached document for *website*, or None.

    Args:
        db: A connected PostgreSQL manager.
        website: The cache key.
        config: Supplies :attr:`~ExtractConfig.cache_ttl_days`.

    Returns:
        The cached document when one exists and is younger than the TTL,
        otherwise None. A database error is reported and treated as a miss —
        the crawler can always fetch the site again, so a broken cache must
        degrade to a slow run rather than a failed one.
    """
    cfg = config or ExtractConfig()
    try:
        row = db.site_crawl.get_site_crawl(website)
    except Exception as exc:  # noqa: BLE001 — a cache miss is always survivable
        logger.warning(f"Could not read the crawl cache for {website}: {exc}")
        return None

    if not row:
        return None
    if is_stale(row.get("fetched_at"), cfg.cache_ttl_days):
        logger.debug(f"{website}: cached crawl is older than {cfg.cache_ttl_days} days")
        return None
    return from_json(row.get("compact_doc") or "")


def store(db, doc: CompactSiteDoc) -> bool:
    """Write *doc* to the cache.

    Documents are stored whatever their status. A ``dead`` or ``junk`` verdict
    is as much a result as a good document — without it the next run would
    re-crawl every unreachable domain in the corpus to learn what this one
    already knows.

    Args:
        db: A connected PostgreSQL manager.
        doc: The document to store.

    Returns:
        True when the row was written. False on failure, which is logged and
        otherwise ignored: the document in hand is still usable, and the only
        cost is crawling this site again next time.
    """
    row = doc.to_row()
    row["compact_doc"] = to_json(doc)
    try:
        db.site_crawl.upsert_site_crawl(row)
        return True
    except Exception as exc:  # noqa: BLE001 — bookkeeping must not fail a crawl
        logger.warning(f"Could not cache the crawl of {doc.website}: {exc}")
        return False


def is_stale(fetched_at: object, ttl_days: int) -> bool:
    """Report whether a stored timestamp has aged past the TTL.

    Args:
        fetched_at: Value from the ``fetched_at`` column — a datetime, an ISO
            string, or None.
        ttl_days: Age in days beyond which a row is stale. Zero or less means
            everything is stale, which is how a caller forces a re-crawl.

    Returns:
        True when the row should be re-crawled. An unreadable or missing
        timestamp counts as stale: re-crawling costs a fetch, while trusting a
        row of unknown age could pin a wrong document in place indefinitely.
    """
    if ttl_days <= 0:
        return True
    if isinstance(fetched_at, str):
        try:
            fetched_at = datetime.fromisoformat(fetched_at)
        except ValueError:
            return True
    if not isinstance(fetched_at, datetime):
        return True

    # Rows come back timezone-aware from TIMESTAMPTZ, but a hand-applied schema
    # or a test double may hand over a naive one; comparing the two raises.
    now = datetime.now(timezone.utc)
    if fetched_at.tzinfo is None:
        now = now.replace(tzinfo=None)
    return fetched_at < now - timedelta(days=ttl_days)


def crawl_cached(
    db,
    website: str,
    config: ExtractConfig | None = None,
    force: bool = False,
) -> CompactSiteDoc:
    """Return the document for *website*, crawling only when needed.

    The one call a caller normally wants: it reads the cache, crawls on a miss
    or an expiry, and stores the result.

    Args:
        db: A connected PostgreSQL manager.
        website: The stored ``companies.website`` value.
        config: Caps, thresholds and TTL.
        force: Skip the cache read and crawl regardless. The stored row is
            still replaced afterwards.

    Returns:
        A :class:`CompactSiteDoc`, from cache or freshly crawled.
    """
    cfg = config or ExtractConfig()
    if not force:
        cached = load(db, website, cfg)
        if cached is not None:
            logger.debug(f"{website}: served from the crawl cache")
            return cached

    doc = crawl(website, cfg)
    store(db, doc)
    return doc
