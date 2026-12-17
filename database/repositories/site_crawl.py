"""The crawl cache: one compact document per crawled website.

``enrichment/site_extractor`` writes a site's verdict here so a re-run reads
it instead of crawling again; the eval harness streams the whole cache. The
document itself is an opaque string to this layer.
"""

from __future__ import annotations

import logging
from collections.abc import Iterator
from typing import TYPE_CHECKING, Optional, Tuple

from psycopg2.extras import RealDictCursor

if TYPE_CHECKING:
    from database.connection import Database

logger = logging.getLogger(__name__)


class SiteCrawlRepository:
    """Reads and writes of ``site_crawl_cache`` (``db.site_crawl``)."""

    def __init__(self, db: Database) -> None:
        """Bind to a database.

        Args:
            db: The connection owner; ``db.connection`` is read on every call.
        """
        self._db = db

    def upsert_site_crawl(self, row: dict) -> None:
        """Store or refresh one crawled site.

        Thread-safe: the statement and its commit run under the write lock.
        Without it, another thread's failed write rolled back this insert on
        the shared connection, or made it fail with "current transaction is
        aborted" (see test_wz_storage).

        Args:
            row: Mapping with ``website`` (required) plus any of ``final_url``,
                ``compact_doc``, ``content_hash``, ``signal_score``,
                ``fetch_method`` and ``status``. Serialising the document is
                the caller's job — this layer stores an opaque string, so the
                document format can change without a migration.

        Raises:
            Exception: Propagated after rollback. A cache write failing is not
                a delivery that cannot be un-sent; the caller decides whether
                to retry the crawl or move on.
        """
        with self._db.write_lock:
            cursor = self._db.connection.cursor()
            try:
                cursor.execute(
                    """
                    INSERT INTO site_crawl_cache (
                        website, final_url, compact_doc, content_hash,
                        signal_score, fetch_method, status, fetched_at
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, clock_timestamp())
                    ON CONFLICT (website) DO UPDATE SET
                        final_url    = EXCLUDED.final_url,
                        compact_doc  = EXCLUDED.compact_doc,
                        content_hash = EXCLUDED.content_hash,
                        signal_score = EXCLUDED.signal_score,
                        fetch_method = EXCLUDED.fetch_method,
                        status       = EXCLUDED.status,
                        fetched_at   = clock_timestamp()
                    """,
                    (
                        row["website"],
                        row.get("final_url", ""),
                        row.get("compact_doc", ""),
                        row.get("content_hash", ""),
                        int(row.get("signal_score", 0)),
                        row.get("fetch_method", ""),
                        row.get("status", "empty"),
                    ),
                )
                self._db.connection.commit()
            except Exception:
                self._db.connection.rollback()
                raise
            finally:
                cursor.close()

    def get_site_crawl(self, website: str) -> Optional[dict]:
        """Return one cached crawl, or None when the site was never crawled.

        Args:
            website: The ``companies.website`` value used as the cache key.

        Returns:
            Dict of the stored columns including ``fetched_at``, or None.
        """
        cursor = self._db.connection.cursor(cursor_factory=RealDictCursor)
        try:
            cursor.execute(
                "SELECT website, final_url, compact_doc, content_hash, "
                "signal_score, fetch_method, status, fetched_at "
                "FROM site_crawl_cache WHERE website = %s",
                (website,),
            )
            row = cursor.fetchone()
        finally:
            cursor.close()
        return dict(row) if row else None

    def iter_site_crawl(
        self,
        limit: Optional[int] = None,
        statuses: Optional[Tuple[str, ...]] = None,
    ) -> Iterator[dict]:
        """Stream the whole crawl cache, one row at a time.

        For offline analysis of the cache as a body of documents — what the
        eval harness samples from. Read-only, and streamed through a server-side
        cursor rather than fetched whole: the cache holds one row per website
        and the corpus is 1.2M companies, so a materialised list is a memory
        cliff waiting for the day the crawl finishes.

        Args:
            limit: Maximum rows to yield; None yields everything.
            statuses: When given, only rows with one of these statuses.

        Yields:
            Dicts of the stored columns, ordered by website so a truncated read
            is at least reproducible.
        """
        conditions = []
        params: list = []
        if statuses:
            conditions.append("status = ANY(%s)")
            params.append(list(statuses))
        where = f"WHERE {' AND '.join(conditions)}" if conditions else ""
        tail = ""
        if limit is not None:
            tail = "LIMIT %s"
            params.append(int(limit))

        # Named cursor => server-side; itersize bounds what psycopg2 buffers.
        cursor = self._db.connection.cursor(
            name="site_crawl_stream", cursor_factory=RealDictCursor
        )
        cursor.itersize = 500
        try:
            cursor.execute(
                f"""
                SELECT website, final_url, compact_doc, content_hash,
                       signal_score, fetch_method, status, fetched_at
                FROM site_crawl_cache
                {where}
                ORDER BY website
                {tail}
                """,
                params,
            )
            for row in cursor:
                yield dict(row)
        finally:
            cursor.close()
            # A named cursor holds a transaction open; the harness is read-only,
            # so end it here rather than leaving the connection idle-in-
            # transaction and blocking the app's schema DDL.
            self._db.connection.rollback()

    #: Websites per statement of the batch reads below.
    _UNCRAWLED_CHUNK = 10_000
    _CRAWLS_CHUNK = 500

    def filter_uncrawled_websites(self, websites: list[str]) -> list[str]:
        """Return the websites that have no ``site_crawl_cache`` row at all.

        Args:
            websites: Candidate websites.

        Returns:
            The uncrawled ones in input order, duplicates and empty values
            dropped. A row of any status counts as crawled: a dead site is
            re-crawled by the cache TTL, not by this queue.
        """
        unique = [w for w in dict.fromkeys(websites) if w]
        uncrawled: list[str] = []
        for start in range(0, len(unique), self._UNCRAWLED_CHUNK):
            rows = self._db.read(
                """
                SELECT t.website
                FROM unnest(%s::text[]) WITH ORDINALITY AS t(website, ord)
                WHERE NOT EXISTS (SELECT 1 FROM site_crawl_cache s
                                  WHERE s.website = t.website)
                ORDER BY t.ord
                """,
                (unique[start:start + self._UNCRAWLED_CHUNK],),
            )
            uncrawled.extend(row[0] for row in rows)
        return uncrawled

    def get_site_crawls(self, websites: list[str]) -> list[dict]:
        """Return the cached crawls of many websites, documents included.

        The batch form of :meth:`get_site_crawl`, for exports.

        Args:
            websites: Websites to read.

        Returns:
            Dicts of every ``site_crawl_cache`` column, in input order; a
            website without a row is left out.
        """
        unique = [w for w in dict.fromkeys(websites) if w]
        crawls: list[dict] = []
        for start in range(0, len(unique), self._CRAWLS_CHUNK):
            crawls.extend(self._db.read(
                """
                SELECT s.website, s.final_url, s.compact_doc, s.content_hash,
                       s.signal_score, s.fetch_method, s.status, s.fetched_at
                FROM unnest(%s::text[]) WITH ORDINALITY AS t(website, ord)
                JOIN site_crawl_cache s ON s.website = t.website
                ORDER BY t.ord
                """,
                (unique[start:start + self._CRAWLS_CHUNK],),
                dict_rows=True,
            ))
        return crawls
