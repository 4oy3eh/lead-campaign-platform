#!/usr/bin/env python3
"""What the extractor would say about a stored document *today*.

The cache is not a record of the current filters. A row keeps the status it was
written with, and the filters have changed since: measured over the first 300
sampled documents, **101 of them (34 %) carry a stored status that the current
code does not reproduce** — 48 rows stored as ``junk`` are ``ok`` today (a
Rossmann branch, four pharmacies, a bakery, a welfare association), 52 stored as
``empty`` are ``ok`` since the size threshold fell from 40 words to 5, and one
stored as ``ok`` is ``junk`` now that hijacked domains are caught.

So every part of this harness replays the verdict over the stored
``assembled_text`` instead of reading the column. Reading it would grade a
version of the extractor that no longer exists — and quietly, because the column
looks authoritative.

Only decisions taken after assembly can be replayed. ``render_threshold_words``
decides whether to re-fetch a page with a browser, so it needs a re-crawl.
"""
from __future__ import annotations

from collections.abc import Iterable

from enrichment.site_extractor import assemble
from enrichment.site_extractor.models import (
    STATUS_DEAD,
    STATUS_EMPTY,
    STATUS_JUNK,
    STATUS_OK,
    CompactSiteDoc,
    ExtractConfig,
)


def current_status(
    doc: CompactSiteDoc,
    config: ExtractConfig | None = None,
    threshold: int | None = None,
    junk_kinds_off: tuple[str, ...] = (),
) -> str:
    """Return the status the current code gives *doc*.

    Args:
        doc: The cached document; its stored ``assembled_text`` is replayed.
        config: Thresholds to apply; defaults to the shipped configuration.
        threshold: Overrides ``signal_threshold_words`` for a simulation.
        junk_kinds_off: Junk verdicts to ignore, for asking what one detector is
            worth.

    Returns:
        One of ``ok`` / ``empty`` / ``junk`` / ``dead``. A ``dead`` row is
        returned unchanged: nothing in the assembled text decides that verdict —
        it means the site never answered — and no threshold brings it back.
    """
    if doc.status == STATUS_DEAD:
        return STATUS_DEAD
    text = doc.assembled_text
    if not text.strip():
        return STATUS_EMPTY

    cfg = config or ExtractConfig()
    limit = cfg.signal_threshold_words if threshold is None else threshold
    score = doc.signal_score or assemble.signal_score(text)
    reason = assemble.detect_junk(text, score)
    if reason and reason not in junk_kinds_off:
        return STATUS_JUNK
    return STATUS_OK if score >= limit else STATUS_EMPTY


def stale_count(
    docs: Iterable[CompactSiteDoc],
    config: ExtractConfig | None = None,
) -> dict[tuple[str, str], int]:
    """Count where the stored status and the replayed one disagree.

    Reported at the top of a scoring run, because a large number here is not
    noise about the harness — it is the size of the gap between what the cache
    says and what the code does, and it decides whether the cache needs a
    re-crawl before anything downstream trusts it.

    Args:
        docs: Cached documents.
        config: Thresholds to replay with.

    Returns:
        ``(stored, replayed)`` to count, disagreements only.
    """
    counts: dict[tuple[str, str], int] = {}
    for doc in docs:
        now = current_status(doc, config)
        if now != doc.status:
            key = (doc.status, now)
            counts[key] = counts.get(key, 0) + 1
    return dict(sorted(counts.items(), key=lambda item: -item[1]))
