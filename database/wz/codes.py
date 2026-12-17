"""WZ 2025 code reads: the current codes per company, streamed or looked up.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from typing import TYPE_CHECKING, Optional

from database.wz.base import WzStoreBase

if TYPE_CHECKING:
    from database.wz.code_store import WZCodeStore


class WzCodeReads(WzStoreBase):
    """Reads of the current codes for the WZ tab and the campaign filter."""

    #: One row per website with a current verdict: its four codes by rank
    #: (``p`` primary, ``s1``..``s3`` secondary). A refusal has all four NULL.
    #: Each group holds at most one code per rank, so MAX only picks it; the
    #: "C" collation spares millions of locale-aware text comparisons.
    _WZ_SITE_CODES_SQL = """
        SELECT cur.website,
               MAX(k.code COLLATE "C") FILTER (WHERE k.rank = 1) AS p,
               MAX(k.code COLLATE "C") FILTER (WHERE k.rank = 2) AS s1,
               MAX(k.code COLLATE "C") FILTER (WHERE k.rank = 3) AS s2,
               MAX(k.code COLLATE "C") FILTER (WHERE k.rank = 4) AS s3
        FROM wz_site_current cur
        LEFT JOIN wz_site_codes k
               ON k.website = cur.website AND k.run_id = cur.run_id
        GROUP BY cur.website
    """

    def iter_wz_assignments(
        self, chunk_size: int = 50_000
    ) -> Iterator[list[tuple[int, str | None, str | None, str | None, str | None]]]:
        """Stream every company's current codes through a server-side cursor.

        Companies resolve through ``companies.website``, so a company added
        after a run gets its site's codes. The read transaction is rolled
        back when the iteration ends, also when the caller stops early.
        Another thread committing on the same connection would close the
        cursor mid-stream, so iterate on a dedicated connection (a worker's
        ``connect(quiet=True)``) when the main one is busy.

        Args:
            chunk_size: Rows per yielded list.

        Yields:
            Lists of ``(company_id, primary, secondary_1, secondary_2,
            secondary_3)`` in no particular order; a refused verdict yields
            ``(company_id, None, None, None, None)``.

        Raises:
            ValueError: *chunk_size* is below 1.
        """
        if chunk_size < 1:
            raise ValueError("chunk_size must be at least 1")
        self._wz_cursor_seq = getattr(self, "_wz_cursor_seq", 0) + 1
        with self._db.write_lock:
            cursor = self._db.connection.cursor(name=f"wz_assignments_{self._wz_cursor_seq}")
            cursor.itersize = chunk_size
        try:
            with self._db.write_lock:
                cursor.execute(
                    "SELECT c.id, w.p, w.s1, w.s2, w.s3 "
                    f"FROM ({self._WZ_SITE_CODES_SQL}) w "
                    "JOIN companies c ON c.website = w.website"
                )
            while True:
                with self._db.write_lock:
                    chunk = cursor.fetchmany(chunk_size)
                if not chunk:
                    break
                yield [tuple(row) for row in chunk]
        finally:
            with self._db.write_lock:
                try:
                    cursor.close()
                except Exception:
                    pass
                try:
                    self._db.connection.rollback()
                except Exception:
                    pass

    def load_wz_code_store(self, chunk_size: int = 50_000,
                           should_stop: "Optional[Callable[[], bool]]" = None) -> WZCodeStore:
        """Stream every company's current codes into a ``WZCodeStore``.

        One row per company whose website has a current verdict, with its
        ``junk_website`` flag and a 64-bit hash of its website (to count
        websites without shipping the text), so the store can count
        companies and websites and align with the campaign filter's company
        store. Like :meth:`iter_wz_assignments`, run it on a dedicated
        connection.

        Measured on a synthetic full-size database (3.2M companies, 2.41M
        analysed websites, 4M codes): the planner's default merge plan took
        31 s on the server, the hash plan with 128 MB ``work_mem`` 21 s, so
        both are set for this one read transaction (``SET LOCAL``).

        Args:
            chunk_size: Rows per fetch.
            should_stop: Polled after every fetched chunk; True ends the read
                (rolled back). A query running on the server is stopped with
                ``conn.cancel()`` from another thread instead.

        Returns:
            ``database.wz.code_store.WZCodeStore``.

        Raises:
            psycopg2.Error: The read failed (the transaction is rolled back).
            database.wz.code_store.WZLoadCancelled: *should_stop* said so.
        """
        from database.wz.code_store import WZCodeStoreBuilder, WZLoadCancelled

        builder = WZCodeStoreBuilder()
        self._wz_cursor_seq = getattr(self, "_wz_cursor_seq", 0) + 1
        with self._db.write_lock:
            cursor = self._db.connection.cursor(name=f"wz_code_store_{self._wz_cursor_seq}")
            cursor.itersize = chunk_size
        try:
            with self._db.write_lock:
                settings = self._db.connection.cursor()
                settings.execute("SET LOCAL enable_mergejoin = off")
                settings.execute("SET LOCAL work_mem = '128MB'")
                settings.close()
                cursor.execute(
                    "SELECT c.id, COALESCE(c.junk_website, FALSE), "
                    "hashtextextended(w.website, 0), w.p, w.s1, w.s2, w.s3 "
                    f"FROM ({self._WZ_SITE_CODES_SQL}) w "
                    "JOIN companies c ON c.website = w.website"
                )
            while True:
                with self._db.write_lock:
                    chunk = cursor.fetchmany(chunk_size)
                if not chunk:
                    break
                builder.add_rows(chunk)
                if should_stop is not None and should_stop():
                    raise WZLoadCancelled()
        finally:
            with self._db.write_lock:
                try:
                    cursor.close()
                except Exception:
                    pass
                try:
                    self._db.connection.rollback()
                except Exception:
                    pass
        return builder.finalize()

    def get_wz_fingerprint(self) -> "Optional[tuple]":
        """A cheap fingerprint of everything :meth:`load_wz_code_store` reads.

        Components: the number of current verdicts, every run's id, published
        flag, ``updated_at`` and site counters (publishing, unpublishing,
        deleting and the usage bookkeeping after each stored batch all change
        them), plus :meth:`get_store_watermark` because codes reach companies
        through ``companies.website``.

        Returns:
            Tuple of strings, or None when unavailable (no WZ tables, no
            connection, a failing watermark): the caller then reads afresh.
        """
        if self._db.conn is None or not self.wz_tables_exist():
            return None
        watermark = self._db.filter_data.get_store_watermark()
        if watermark is None:
            return None
        rows = self._wz_read(
            """
            SELECT (SELECT COUNT(*) FROM wz_site_current),
                   (SELECT COALESCE(string_agg(
                        id || ':' || published || ':' || updated_at || ':'
                        || sites_coded || ':' || sites_refused, ',' ORDER BY id), '')
                    FROM wz_runs)
            """,
            (),
        )
        current, runs = rows[0]
        return (str(current), runs) + tuple(watermark)

    def get_wz_codes_for_companies(
        self, company_ids: list[int]
    ) -> dict[int, list[dict]]:
        """Return the current codes of the given companies.

        Args:
            company_ids: Company ids.

        Returns:
            ``{company_id: [code, ...]}`` for companies whose website has a
            current verdict; each code a dict with ``rank``, ``code``,
            ``confidence``, ``self_confidence``, ``retriever_rank`` and
            ``run_id``, in rank order. A refused verdict maps to an empty
            list; an unclassified company is absent.
        """
        ids = list(dict.fromkeys(int(i) for i in company_ids))
        codes: dict[int, list[dict]] = {}
        for chunk in self._wz_chunks(ids, 10_000):
            rows = self._wz_read(
                """
                SELECT c.id AS company_id, cur.run_id, k.rank, k.code,
                       k.confidence, k.self_confidence, k.retriever_rank
                FROM companies c
                JOIN wz_site_current cur ON cur.website = c.website
                LEFT JOIN wz_site_codes k
                       ON k.website = cur.website AND k.run_id = cur.run_id
                WHERE c.id = ANY(%s)
                ORDER BY c.id, k.rank
                """,
                (chunk,),
                dict_rows=True,
            )
            for row in rows:
                entry = codes.setdefault(row.pop("company_id"), [])
                if row["code"] is not None:
                    entry.append(row)
        return codes

    def get_wz_codes_for_website(self, website: str) -> list[dict]:
        """Return a website's current codes.

        Args:
            website: The ``companies.website`` value.

        Returns:
            Dicts with ``rank``, ``code``, ``confidence``, ``self_confidence``,
            ``retriever_rank`` and ``run_id`` in rank order; empty when the
            site is unclassified or its current verdict is a refusal.
        """
        return self._wz_read(
            """
            SELECT k.rank, k.code, k.confidence, k.self_confidence,
                   k.retriever_rank, cur.run_id
            FROM wz_site_current cur
            JOIN wz_site_codes k
              ON k.website = cur.website AND k.run_id = cur.run_id
            WHERE cur.website = %s
            ORDER BY k.rank
            """,
            (website,),
            dict_rows=True,
        )
