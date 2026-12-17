#!/usr/bin/env python3
"""Which cached sites are worth a reader's time — the sampling frame.

The cache holds every site the crawler reached. The business does not want
every site: a Rossmann branch page and a Facebook profile are not leads, and
reading three hundred documents is expensive enough that a third of them should
not be spent on companies nobody will ever contact.

Two rules, both off unless asked for, both recorded in the run's meta file
because they change what every downstream figure is *about* — a precision
measured on this frame describes small-business leads, not the whole cache.

.. warning::

   ``companies.is_excluded`` is a **legacy** column and the project rules forbid
   it in application queries: it is written by old data-collection scripts, it
   mixes unrelated reasons, and it has false positives — of thirteen it flags in
   the first sample, three are the kind of organisation the business explicitly
   wants (a water-management association filed under "Legal/Law firm", a health
   insurer and a municipal social service filed under "No website").

   It appears here, in one offline read-only module, on the operator's explicit
   instruction, and nowhere else. Nothing in this package writes it, and no
   application query may learn about it from here. A site is dropped only when
   **every** company behind it is flagged, so a shared site with one live
   company on it survives.
"""
from __future__ import annotations

import logging
import re
from collections.abc import Iterable
from dataclasses import dataclass

from enrichment.site_extractor.models import CompactSiteDoc

logger = logging.getLogger(__name__)

# Host of a URL: scheme and "www." stripped, path dropped, lowercased. The same
# expression is applied inside PostgreSQL when counting companies per host, so
# the two sides of the comparison normalise identically.
_HOST_RE = re.compile(r"^https?://(?:www\.)?", re.IGNORECASE)

_COUNT_SQL = """
SELECT split_part(regexp_replace(lower(website), '^https?://(www\\.)?', ''), '/', 1)
           AS host,
       COUNT(*) AS companies,
       COUNT(*) FILTER (WHERE is_excluded) AS excluded
FROM companies
WHERE website IS NOT NULL AND website <> ''
GROUP BY 1
"""

_SITE_SQL = """
SELECT s.website,
       COUNT(c.id) AS companies,
       COUNT(*) FILTER (WHERE c.is_excluded) AS excluded
FROM site_crawl_cache s
LEFT JOIN companies c ON c.website = s.website
GROUP BY s.website
"""


@dataclass(frozen=True)
class SiteFacts:
    """What the company table knows about one cached site.

    Attributes:
        companies: Company rows carrying this exact website.
        excluded: How many of those are flagged with the legacy column.
        host_companies: Company rows on the same host, counting every path —
            the chain signal. A florist has one; ``rossmann.de`` has 1,914.
    """

    companies: int = 0
    excluded: int = 0
    host_companies: int = 0

    @property
    def all_excluded(self) -> bool:
        """Whether every company behind this site is flagged."""
        return self.companies > 0 and self.excluded == self.companies


def host_of(url: str) -> str:
    """Return the host of *url*, without scheme, ``www.`` or path.

    Args:
        url: A website value as stored in the database.

    Returns:
        Lowercase host, or "" when there is nothing to take.
    """
    stripped = _HOST_RE.sub("", (url or "").strip().lower())
    return stripped.split("/")[0]


def load_facts(db) -> dict[str, SiteFacts]:
    """Read the frame facts for every cached site.

    Args:
        db: A connected PostgreSQL manager.

    Returns:
        Website to :class:`SiteFacts`. Sites with no company row at all get a
        zeroed entry rather than being missing, so a caller never has to guess
        what an absent key means.
    """
    per_host: dict[str, tuple[int, int]] = {}
    per_site: dict[str, tuple[int, int]] = {}
    cursor = db.conn.cursor()
    try:
        cursor.execute(_COUNT_SQL)
        per_host = {row[0]: (row[1], row[2]) for row in cursor.fetchall()}
        cursor.execute(_SITE_SQL)
        per_site = {row[0]: (row[1], row[2]) for row in cursor.fetchall()}
    finally:
        cursor.close()
        db.conn.rollback()

    facts: dict[str, SiteFacts] = {}
    for website, (companies, excluded) in per_site.items():
        host_count = per_host.get(host_of(website), (0, 0))[0]
        facts[website] = SiteFacts(companies, excluded, host_count)
    return facts


def keep(
    facts: SiteFacts,
    exclude_legacy: bool = False,
    max_host_companies: int = 0,
) -> bool:
    """Decide whether a site belongs in the reading frame.

    Args:
        facts: What the company table knows about it.
        exclude_legacy: Drop the site when every company on it carries the
            legacy ``is_excluded`` flag.
        max_host_companies: Drop the site when its host carries more than this
            many companies — the chain/franchise signal. Zero disables the rule.

    Returns:
        True when the site should be sampled from.
    """
    if exclude_legacy and facts.all_excluded:
        return False
    if 0 < max_host_companies < facts.host_companies:
        return False
    return True


def apply(
    docs: Iterable[CompactSiteDoc],
    facts: dict[str, SiteFacts],
    exclude_legacy: bool = False,
    max_host_companies: int = 0,
) -> tuple[list[CompactSiteDoc], dict[str, int]]:
    """Filter a corpus down to the reading frame.

    Args:
        docs: The cached documents.
        facts: Result of :func:`load_facts`.
        exclude_legacy: See :func:`keep`.
        max_host_companies: See :func:`keep`.

    Returns:
        Pair of (kept documents, counts per reason dropped). A document with no
        facts at all is kept: absence of evidence about a site is not evidence
        that it is junk.
    """
    kept: list[CompactSiteDoc] = []
    dropped = {"legacy_excluded": 0, "chain_host": 0}
    for doc in docs:
        found = facts.get(doc.website, SiteFacts())
        if exclude_legacy and found.all_excluded:
            dropped["legacy_excluded"] += 1
            continue
        if 0 < max_host_companies < found.host_companies:
            dropped["chain_host"] += 1
            continue
        kept.append(doc)
    logger.info(
        f"Frame: kept {len(kept)}, dropped {dropped['legacy_excluded']} legacy-"
        f"excluded and {dropped['chain_host']} chain-host documents"
    )
    return kept, dropped
