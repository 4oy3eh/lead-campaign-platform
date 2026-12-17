"""WZ 2025 queues: what a selection or scope still needs, and the retrieval cache.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

from database.wz.base import WzStoreBase

if TYPE_CHECKING:
    # These methods use helpers of sibling mixins, so they run on the
    # composed store only (``self: WzStore``).
    from database.wz.store import WzStore

#: Default tries per document, for the signatures below.
WZ_MAX_ATTEMPTS = WzStoreBase.WZ_MAX_ATTEMPTS


class WzQueueReads(WzStoreBase):
    """Selection and scope counts, the classification queue, verdict reuse and retrieval cache."""

    def count_wz_selection(self, selection, run_id: int | None = None) -> dict:
        """Count a selection's websites and how far the pipeline has got.

        Args:
            selection: ``WZSelection``.
            run_id: The run whose verdicts and contacts to count, or None.

        Returns:
            ``websites`` (distinct), ``crawled`` (a cache row of any status),
            ``crawled_ok``, ``dead``, ``unusable`` (``junk`` or ``empty``),
            ``classified`` (a coded or refused verdict for the current
            document) and ``contacts`` (read for that document).
        """
        predicate, params = self._wz_selection_sql(selection)
        rows = self._wz_read(
            f"""
            WITH sel AS (SELECT DISTINCT c.website FROM companies c
                         WHERE {predicate})
            SELECT count(*), count(s.website),
                   count(*) FILTER (WHERE s.status = 'ok'),
                   count(*) FILTER (WHERE s.status = 'dead'),
                   count(*) FILTER (WHERE s.status IN ('junk', 'empty')),
                   count(r.website) FILTER (
                       WHERE r.outcome IN ('coded', 'refused')
                         AND r.content_hash = COALESCE(s.content_hash, '')),
                   count(r.website) FILTER (
                       WHERE r.contacts->>'status' = 'ok'
                         AND r.contacts->>'content_hash' = r.content_hash)
            FROM sel
            LEFT JOIN site_crawl_cache s ON s.website = sel.website
            LEFT JOIN wz_site_results r
                   ON r.website = sel.website AND r.run_id = %s
            """,
            (*params, run_id),
        )
        names = ("websites", "crawled", "crawled_ok", "dead", "unusable",
                 "classified", "contacts")
        return dict(zip(names, (int(value or 0) for value in rows[0])))

    def next_wz_uncrawled(self, selection, limit: int, seed: int) -> list[str]:
        """The next websites of a selection that have no crawl cache row.

        In the order of ``md5(website || '|' || seed)``, the order a
        ``--sample`` with that seed draws in, so a pipeline and a sample
        agree on which websites come first.

        Args:
            selection: ``WZSelection``.
            limit: At most this many.
            seed: Seed of the hash order.

        Returns:
            Websites, first in hash order first.
        """
        predicate, params = self._wz_selection_sql(selection)
        rows = self._wz_read(
            f"""
            WITH sel AS (SELECT DISTINCT c.website FROM companies c
                         WHERE {predicate})
            SELECT sel.website FROM sel
            WHERE NOT EXISTS (SELECT 1 FROM site_crawl_cache s
                              WHERE s.website = sel.website)
            ORDER BY md5(sel.website || '|' || %s), sel.website
            LIMIT %s
            """,
            (*params, str(seed), int(limit)),
        )
        return [website for (website,) in rows]

    def wz_clock(self):
        """The database's current time, the clock ``fetched_at`` is written by.

        Returns:
            An aware ``datetime`` (``clock_timestamp()``, not the start of
            an open transaction).
        """
        return self._wz_read("SELECT clock_timestamp()", ())[0][0]

    def get_wz_dead_websites(self, selection, before, limit: int) -> list[str]:
        """Websites of a selection whose last crawl found them dead before *before*.

        A retry stores a new row with a new ``fetched_at``, so a website is
        offered once per *before*: the pipeline passes the time it started.

        Args:
            selection: ``WZSelection``.
            before: Only crawls older than this (``datetime``, aware).
            limit: At most this many.

        Returns:
            Websites, longest dead first.
        """
        predicate, params = self._wz_selection_sql(selection)
        rows = self._wz_read(
            f"""
            WITH sel AS (SELECT DISTINCT c.website FROM companies c
                         WHERE {predicate})
            SELECT s.website FROM sel
            JOIN site_crawl_cache s ON s.website = sel.website
            WHERE s.status = 'dead' AND s.fetched_at < %s
            ORDER BY s.fetched_at, s.website
            LIMIT %s
            """,
            (*params, before, int(limit)),
        )
        return [website for (website,) in rows]

    def get_wz_selection_queue(
        self, selection, run_id: int, limit: int,
        max_attempts: int = WZ_MAX_ATTEMPTS, skip_classified: bool = False,
    ) -> list[str]:
        """Websites of a selection the run still has to classify, not in flight.

        The same condition as :meth:`get_wz_docs_to_classify`, read from the
        selection instead of a list, without the websites whose judge request
        is still open at Google. Earliest crawled first.

        Args:
            selection: ``WZSelection``.
            run_id: The run.
            limit: At most this many.
            max_attempts: Tries per document after which an error sticks.
            skip_classified: The app's mode: also leave out websites whose
                current verdict (``wz_site_current``) comes from another run,
                and websites with a judge request open in ANY run. A new
                classifier (another judge profile, an updated prompt, index
                or catalog) then never pays again for a website already
                classified, nor for one whose verdict an earlier run's job
                still owes.

        Returns:
            Websites to hand to ``batch_jobs.submit_run``.
        """
        predicate, params = self._wz_selection_sql(selection)
        if skip_classified:
            extra = """AND NOT EXISTS (SELECT 1 FROM wz_site_current cur
                                       WHERE cur.website = s.website AND cur.run_id <> %s)"""
            in_flight_run = ""
        else:
            extra, in_flight_run = "", "AND j.run_id = %s"
        rows = self._wz_read(
            f"""
            WITH sel AS (SELECT DISTINCT c.website FROM companies c
                         WHERE {predicate})
            SELECT s.website FROM sel
            JOIN site_crawl_cache s ON s.website = sel.website
            LEFT JOIN wz_site_results r
                   ON r.website = s.website AND r.run_id = %s
            {self._WZ_QUEUE_WHERE}
              {extra}
              AND NOT EXISTS (
                  SELECT 1 FROM wz_batch_requests q
                  JOIN wz_batch_jobs j ON j.id = q.job_id
                  WHERE q.website = s.website {in_flight_run}
                    AND q.resolved_at IS NULL
                    AND COALESCE(j.task, 'judge') = 'judge')
            ORDER BY s.fetched_at, s.website
            LIMIT %s
            """,
            (*params, run_id, max_attempts, max_attempts, run_id, int(limit)),
        )
        return [website for (website,) in rows]

    def get_wz_current_contacts_queue(
        self: WzStore, selection, limit: int, max_attempts: int | None = None,
    ) -> list[tuple[int, str]]:
        """Websites of a selection whose CURRENT verdict still lacks contacts.

        The condition of :meth:`get_wz_selection_contacts_queue`, applied to
        each website's current verdict (``wz_site_current``), whichever run
        gave it: the app's mode, where a new classifier skips websites an
        earlier run classified, so their contacts are read on that run's row.

        Args:
            selection: ``WZSelection``.
            limit: At most this many.
            max_attempts: Failed reads of a document before it drops out;
                :attr:`WZ_CONTACTS_MAX_ATTEMPTS` when None.

        Returns:
            ``(run id, website)`` pairs, oldest verdict first; submit each
            run's websites with ``contacts_batch.submit_contacts`` on that run.
        """
        cap = self.WZ_CONTACTS_MAX_ATTEMPTS if max_attempts is None else max_attempts
        predicate, params = self._wz_selection_sql(selection)
        rows = self._wz_read(
            f"""
            WITH sel AS (SELECT DISTINCT c.website FROM companies c
                         WHERE {predicate})
            SELECT r.run_id, r.website FROM sel
            JOIN wz_site_current cur ON cur.website = sel.website
            JOIN wz_site_results r ON r.website = cur.website AND r.run_id = cur.run_id
            JOIN site_crawl_cache s ON s.website = r.website
                 AND COALESCE(s.content_hash, '') = r.content_hash
                 AND s.status = 'ok'
            {self._WZ_CONTACTS_QUEUE_WHERE}
              AND NOT EXISTS (
                  SELECT 1 FROM wz_batch_requests q
                  JOIN wz_batch_jobs j ON j.id = q.job_id
                  WHERE q.website = r.website AND j.run_id = r.run_id
                    AND q.resolved_at IS NULL AND j.task = 'contacts')
            ORDER BY r.classified_at, r.website
            LIMIT %s
            """,
            (*params, cap, int(limit)),
        )
        return [(int(run_id), website) for run_id, website in rows]

    def get_wz_selection_contacts_queue(
        self: WzStore, selection, run_id: int, limit: int, max_attempts: int | None = None,
    ) -> list[str]:
        """Websites of a selection whose contacts still have to be read.

        The condition of :meth:`get_wz_contacts_queue`, read from the
        selection, without the websites whose contacts request is open.

        Args:
            selection: ``WZSelection``.
            run_id: The run.
            limit: At most this many.
            max_attempts: Failed reads of a document before it drops out;
                :attr:`WZ_CONTACTS_MAX_ATTEMPTS` when None.

        Returns:
            Websites to hand to ``contacts_batch.submit_contacts``.
        """
        cap = self.WZ_CONTACTS_MAX_ATTEMPTS if max_attempts is None else max_attempts
        predicate, params = self._wz_selection_sql(selection)
        rows = self._wz_read(
            f"""
            WITH sel AS (SELECT DISTINCT c.website FROM companies c
                         WHERE {predicate})
            SELECT r.website FROM sel
            JOIN wz_site_results r ON r.website = sel.website AND r.run_id = %s
            JOIN site_crawl_cache s ON s.website = r.website
                 AND COALESCE(s.content_hash, '') = r.content_hash
                 AND s.status = 'ok'
            {self._WZ_CONTACTS_QUEUE_WHERE}
              AND NOT EXISTS (
                  SELECT 1 FROM wz_batch_requests q
                  JOIN wz_batch_jobs j ON j.id = q.job_id
                  WHERE q.website = r.website AND j.run_id = %s
                    AND q.resolved_at IS NULL AND j.task = 'contacts')
            ORDER BY r.classified_at, r.website
            LIMIT %s
            """,
            (*params, run_id, cap, run_id, int(limit)),
        )
        return [website for (website,) in rows]

    def get_wz_scope_websites(self, scope: str) -> list[str]:
        """Return the distinct websites of the companies in a named scope.

        Args:
            scope: A key of ``database.wz.scope.SCOPES``.

        Returns:
            Non-empty ``companies.website`` values, distinct, sorted by the
            database collation. A run that stops early would cover the head
            of the alphabet only: sample the list rather than truncate it.

        Raises:
            ValueError: *scope* is not a known scope name.
        """
        predicate = self._wz_scope_sql(scope)
        rows = self._wz_read(
            "SELECT DISTINCT c.website FROM companies c "
            f"WHERE {predicate} "
            "AND c.website IS NOT NULL AND c.website <> '' "
            "ORDER BY c.website",
            (),
        )
        return [row[0] for row in rows]

    def count_wz_scope(
        self, scope: str, run_id: int | None = None
    ) -> dict[str, int]:
        """Count a scope's websites and how far they are crawled and coded.

        Args:
            scope: A key of ``database.wz.scope.SCOPES``.
            run_id: The run whose progress to report, or None.

        Returns:
            ``websites`` (distinct, non-empty), ``companies`` (in scope with
            a website), ``crawled`` (a ``site_crawl_cache`` row of any
            status), ``crawled_ok`` (status ``ok``, i.e. classifiable),
            ``uncrawled``, ``published`` (a current published verdict), then
            for a run: ``classified`` (a coded or refused verdict for the
            current document), ``failed`` (the current document used up
            ``WZ_MAX_ATTEMPTS`` tries, as an error row or as pending tries
            behind an older verdict) and ``to_classify`` (exactly what
            :meth:`get_wz_docs_to_classify` would return), so
            ``crawled_ok == classified + failed + to_classify``. Without a run,
            ``classified`` is ``published``, ``failed`` is 0 and
            ``to_classify`` counts the classifiable sites that have no
            published verdict. Finally ``<part>_websites`` and
            ``<part>_companies`` per part of the scope, so a part that
            silently stops matching shows up as a zero. Parts may overlap.

        Raises:
            ValueError: *scope* is not a known scope name.
        """
        from database.wz.scope import scope_parts

        predicate = self._wz_scope_sql(scope)
        parts = [
            (name, sql.replace("%", "%%")) for name, sql in scope_parts(scope)
        ]
        flags = ", ".join(f"({sql}) AS p{i}" for i, (_, sql) in enumerate(parts))
        site_flags = ", ".join(f"bool_or(p{i}) AS p{i}" for i in range(len(parts)))
        part_counts = "".join(
            f", (SELECT count(*) FROM scoped WHERE p{i}) AS p{i}_companies"
            f", count(*) FILTER (WHERE p{i}) AS p{i}_websites"
            for i in range(len(parts))
        )
        rows = self._wz_read(
            f"""
            WITH scoped AS (
                SELECT c.website, {flags}
                FROM companies c
                WHERE {predicate}
                  AND c.website IS NOT NULL AND c.website <> ''
            ), sites AS (
                SELECT website, {site_flags} FROM scoped GROUP BY website
            ), state AS (
                SELECT s.*,
                       k.website IS NOT NULL AS crawled,
                       COALESCE(k.status = 'ok', FALSE) AS ok,
                       COALESCE(k.content_hash, '') AS doc_hash,
                       r.outcome, r.content_hash AS result_hash, r.attempts,
                       COALESCE(r.pending_hash = COALESCE(k.content_hash, '')
                                AND r.pending_attempts >= %s, FALSE)
                           AS pending_spent,
                       EXISTS (SELECT 1 FROM wz_site_current cur
                               WHERE cur.website = s.website) AS published
                FROM sites s
                LEFT JOIN site_crawl_cache k ON k.website = s.website
                LEFT JOIN wz_site_results r
                       ON r.website = s.website AND r.run_id = %s
            )
            SELECT (SELECT count(*) FROM scoped) AS companies,
                   count(*) AS websites,
                   count(*) FILTER (WHERE crawled) AS crawled,
                   count(*) FILTER (WHERE ok) AS crawled_ok,
                   count(*) FILTER (WHERE published) AS published,
                   count(*) FILTER (WHERE ok AND NOT published) AS unpublished_ok,
                   count(*) FILTER (
                       WHERE ok AND outcome IN ('coded', 'refused')
                         AND result_hash = doc_hash) AS classified,
                   count(*) FILTER (
                       WHERE ok AND (
                           (outcome = 'error' AND result_hash = doc_hash
                            AND attempts >= %s)
                           OR (outcome IN ('coded', 'refused')
                               AND result_hash <> doc_hash AND pending_spent))
                   ) AS failed,
                   count(*) FILTER (
                       WHERE ok AND (outcome IS NULL
                                     OR (result_hash <> doc_hash
                                         AND NOT pending_spent)
                                     OR (outcome = 'error' AND attempts < %s))
                   ) AS to_classify
                   {part_counts}
            FROM state
            """,
            # In text order: pending_spent, the run join, failed, to_classify.
            (self.WZ_MAX_ATTEMPTS, run_id, self.WZ_MAX_ATTEMPTS,
             self.WZ_MAX_ATTEMPTS),
            dict_rows=True,
        )
        row = rows[0]
        counts = {
            "websites": int(row["websites"]),
            "companies": int(row["companies"]),
            "crawled": int(row["crawled"]),
            "crawled_ok": int(row["crawled_ok"]),
            "uncrawled": int(row["websites"]) - int(row["crawled"]),
            "published": int(row["published"]),
        }
        if run_id is None:
            counts["classified"] = counts["published"]
            counts["failed"] = 0
            counts["to_classify"] = int(row["unpublished_ok"])
        else:
            counts["classified"] = int(row["classified"])
            counts["failed"] = int(row["failed"])
            counts["to_classify"] = int(row["to_classify"])
        for i, (name, _) in enumerate(parts):
            counts[f"{name}_websites"] = int(row[f"p{i}_websites"])
            counts[f"{name}_companies"] = int(row[f"p{i}_companies"])
        return counts

    def get_wz_docs_to_classify(
        self,
        websites: list[str],
        run_id: int,
        max_attempts: int = WZ_MAX_ATTEMPTS,
    ) -> list[dict]:
        """Return the cached documents a run still has to classify.

        A website qualifies when its ``site_crawl_cache`` row has status
        ``ok`` and the run has no result for it, or the stored result was
        made for different content (``content_hash`` changed) and that
        content has not used up *max_attempts* pending tries, or it is an
        error with fewer than *max_attempts* tries on this document. A site
        whose newer content keeps failing therefore stops being queued, and
        :meth:`count_wz_scope` counts it as failed.

        Every row carries the full document, so pass a few hundred websites
        at a time rather than a whole scope.

        Args:
            websites: Websites to consider, e.g. a slice of
                :meth:`get_wz_scope_websites`.
            run_id: The run being worked on.
            max_attempts: Tries per document after which an error sticks.

        Returns:
            Dicts with ``website``, ``content_hash``, ``compact_doc`` (the
            JSON ``CompactSiteDoc``), ``previous_outcome`` (None when the run
            has no result yet) and ``attempts``: the failed tries already
            spent on THIS document (0 when none), in input order.
        """
        unique = [w for w in dict.fromkeys(websites) if w]
        docs: list[dict] = []
        for chunk in self._wz_chunks(unique, 5_000):
            docs.extend(self._wz_read(
                f"""
                SELECT s.website, COALESCE(s.content_hash, '') AS content_hash,
                       s.compact_doc, r.outcome AS previous_outcome,
                       CASE WHEN r.outcome = 'error'
                                 AND r.content_hash = COALESCE(s.content_hash, '')
                            THEN r.attempts
                            WHEN r.pending_hash = COALESCE(s.content_hash, '')
                            THEN r.pending_attempts
                            ELSE 0 END AS attempts
                {self._WZ_QUEUE_SQL}
                ORDER BY t.ord
                """,
                (chunk, run_id, max_attempts, max_attempts),
                dict_rows=True,
            ))
        return docs

    #: FROM and WHERE of the classification queue, shared by
    #: get_wz_docs_to_classify and get_wz_queue_websites. Parameters: the
    #: websites, the run id and max_attempts twice.
    #: WHERE of the classification queue over ``site_crawl_cache s`` LEFT
    #: JOIN ``wz_site_results r``. Parameters: max_attempts twice.
    _WZ_QUEUE_WHERE = """
        WHERE s.status = 'ok'
          AND (r.website IS NULL
               OR (r.content_hash <> COALESCE(s.content_hash, '')
                   AND NOT COALESCE(
                       r.pending_hash = COALESCE(s.content_hash, '')
                       AND r.pending_attempts >= %s, FALSE))
               OR (r.outcome = 'error' AND r.attempts < %s))
    """
    _WZ_QUEUE_SQL = """
        FROM unnest(%s::text[]) WITH ORDINALITY AS t(website, ord)
        JOIN site_crawl_cache s ON s.website = t.website
        LEFT JOIN wz_site_results r
               ON r.website = s.website AND r.run_id = %s
    """ + _WZ_QUEUE_WHERE

    def get_wz_queue_websites(
        self,
        websites: list[str],
        run_id: int,
        max_attempts: int = WZ_MAX_ATTEMPTS,
    ) -> list[str]:
        """Which of these websites :meth:`get_wz_docs_to_classify` would return.

        The same rule without the documents, so a whole scope can be checked
        at once.

        Args:
            websites: Websites to consider.
            run_id: The run being worked on.
            max_attempts: Tries per document after which an error sticks.

        Returns:
            The websites still to classify, in input order.
        """
        unique = [w for w in dict.fromkeys(websites) if w]
        queued: list[str] = []
        for chunk in self._wz_chunks(unique, 5_000):
            queued.extend(website for (website,) in self._wz_read(
                f"SELECT s.website {self._WZ_QUEUE_SQL} ORDER BY t.ord",
                (chunk, run_id, max_attempts, max_attempts),
            ))
        return queued

    def get_wz_reusable_results(
        self, run_id: int, content_hashes: list[str]
    ) -> dict[str, dict]:
        """Find verdicts of this run that other websites can reuse.

        Two websites serving identical text get the same verdict from the
        same configuration, so the second one need not be judged again.

        Args:
            run_id: The run; reuse never crosses runs.
            content_hashes: Document hashes about to be classified.

        Returns:
            ``{content_hash: result}`` for hashes the run already has a coded
            or refused verdict for. Each result has the shape
            :meth:`store_wz_results` takes (``website`` is the source site,
            ``codes`` in rank order, no token counts), so storing it for
            another website means replacing ``website`` only.
        """
        hashes = [h for h in dict.fromkeys(content_hashes) if h]
        found: dict[str, dict] = {}
        for chunk in self._wz_chunks(hashes, 5_000):
            rows = self._wz_read(
                """
                SELECT DISTINCT ON (r.content_hash)
                       r.content_hash, r.website, r.outcome, r.language,
                       r.language_mismatch, r.score_margin, r.evidence,
                       r.reasoning
                FROM wz_site_results r
                WHERE r.run_id = %s AND r.content_hash = ANY(%s)
                  AND r.outcome <> 'error'
                ORDER BY r.content_hash, r.classified_at, r.website
                """,
                (run_id, chunk),
                dict_rows=True,
            )
            for row in rows:
                found[row["content_hash"]] = {**row, "codes": []}
        by_source = {result["website"]: result for result in found.values()}
        for chunk in self._wz_chunks(list(by_source), 5_000):
            rows = self._wz_read(
                """
                SELECT website, code, confidence, self_confidence,
                       retriever_rank
                FROM wz_site_codes
                WHERE run_id = %s AND website = ANY(%s)
                ORDER BY website, rank
                """,
                (run_id, chunk),
                dict_rows=True,
            )
            for row in rows:
                by_source[row.pop("website")]["codes"].append(row)
        return found

    def get_wz_retrieval(
        self, websites: list[str], space_key: str, index_sha256: str
    ) -> dict[str, list[tuple[str, float]]]:
        """Read cached retrieval candidates that are still valid.

        Entries are kept per website, embedding space and index file, so
        runs in different spaces never evict each other. An entry is valid
        only for the document it was computed from: its ``content_hash`` must
        match the website's current ``site_crawl_cache`` row.

        Args:
            websites: Websites to look up.
            space_key: ``EmbeddingConfig.space_key()`` of the current run.
            index_sha256: sha256 of the current ``wz_index.npz``.

        Returns:
            ``{website: [(code, cosine), ...]}`` best first, for the hits
            only. An entry holds as many candidates as were stored; a run
            needing more must retrieve again.
        """
        unique = [w for w in dict.fromkeys(websites) if w]
        cached: dict[str, list[tuple[str, float]]] = {}
        for chunk in self._wz_chunks(unique, 5_000):
            rows = self._wz_read(
                """
                SELECT r.website, r.candidates
                FROM wz_retrieval_cache r
                JOIN site_crawl_cache s
                  ON s.website = r.website AND s.content_hash = r.content_hash
                WHERE r.website = ANY(%s)
                  AND r.embedding_space_key = %s AND r.index_sha256 = %s
                """,
                (chunk, space_key, index_sha256),
            )
            for website, candidates in rows:
                cached[website] = [
                    (str(code), float(score)) for code, score in candidates
                ]
        return cached

    def store_wz_retrieval(self, rows: list[dict]) -> None:
        """Store retrieval candidates, replacing the entry of the same space.

        One entry per (website, embedding space, index file): storing for
        another space or index build adds an entry instead of evicting one.

        Args:
            rows: Dicts with ``website``, ``content_hash``,
                ``embedding_space_key``, ``index_sha256`` and ``candidates``
                (``[(code, cosine), ...]`` best first).

        Raises:
            ValueError: A row lacks a field, or one (website, space, index)
                appears twice.
            WZBusyError: A lock wait ran out; nothing was written.
        """
        from psycopg2.extras import execute_values

        required = ("website", "content_hash", "embedding_space_key",
                    "index_sha256", "candidates")
        values = []
        seen: set[tuple[str, str, str]] = set()
        for row in rows:
            missing = [key for key in required if row.get(key) in (None, "")]
            if missing:
                raise ValueError(f"WZ retrieval row lacks {missing}")
            key = (row["website"], row["embedding_space_key"],
                   row["index_sha256"])
            if key in seen:
                raise ValueError(f"retrieval entry {key!r} appears twice")
            seen.add(key)
            candidates = [[str(code), float(score)]
                          for code, score in row["candidates"]]
            values.append((
                row["website"], row["content_hash"], row["embedding_space_key"],
                row["index_sha256"], json.dumps(candidates),
            ))
        if not values:
            return
        with self._wz_transaction() as cursor:
            execute_values(
                cursor,
                """
                INSERT INTO wz_retrieval_cache (website, content_hash,
                    embedding_space_key, index_sha256, candidates)
                VALUES %s
                ON CONFLICT (website, embedding_space_key, index_sha256)
                DO UPDATE SET
                    content_hash = EXCLUDED.content_hash,
                    candidates   = EXCLUDED.candidates,
                    created_at   = NOW()
                """,
                values,
                template="(%s, %s, %s, %s, %s::jsonb)",
            )
