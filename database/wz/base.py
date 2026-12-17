"""WZ 2025 storage: schema constants, the busy error and shared helpers.

:class:`WzStoreBase` holds what every part of :class:`database.wz.WzStore`
uses: the table DDL and the constants that go with it, :class:`WZBusyError`,
the transaction and read helpers with WZ lock bounds, and the selection
predicate. The sub-domains (queues, runs and results, code reads, contacts,
batch jobs, service and locks) are mixins over this base in the sibling
modules; ``store.py`` puts them together.
"""

from __future__ import annotations

import re
from collections.abc import Generator, Iterator
from contextlib import contextmanager
from typing import TYPE_CHECKING

from psycopg2.extras import RealDictCursor

from database.sql_filters import CampaignFilter

if TYPE_CHECKING:
    from psycopg2.extensions import cursor as Cursor

    from database.connection import Database


class WzStoreBase:
    """Constants and helpers shared by every part of :class:`WzStore`.

    Attributes:
        WZ_LOCK_TIMEOUT: Bound on every lock wait of a WZ write; an instance
            may override it (tests do).
        WZ_IDLE_TIMEOUT: Bound on an idle WZ write transaction.
    """

    def __init__(self, db: Database) -> None:
        """Bind to a database.

        Args:
            db: The connection owner; ``db.connection`` is read on every call.
        """
        self._db = db

    # =========================================================================
    # WZ 2025 (enrichment/wz_classifier): versioned industry codes per website
    # =========================================================================
    #
    # Codes are keyed by website, like site_crawl_cache: a code is a function
    # of (website document, classifier configuration). Companies resolve
    # through companies.website at read time, so a company inserted after a
    # run still gets its site's codes, and no column is added to companies.
    #
    #   wz_runs             one row per classifier configuration (config_key)
    #   wz_site_results     one verdict per (website, run): coded|refused|error
    #   wz_site_codes       up to three codes per verdict, rank 1 = primary
    #   wz_site_current     per website: the newest published run's verdict
    #   wz_retrieval_cache  top-K candidates per website document and index
    #   wz_batch_jobs       Gemini Batch API jobs of a run, recorded before upload
    #   wz_batch_requests   per job: JSONL key -> website, resolved exactly once
    #
    # The website key is the companies.website value exactly as stored,
    # the same key site_crawl_cache uses; nothing normalises it.

    #: The schema in creation order. The Alembic baseline revision
    #: (migrations/versions/0001_baseline.py) creates the tables with the same
    #: statements and test_wz_storage pins the two together; the export script
    #: (enrichment.wz_classifier.export) writes them for another database.
    WZ_DDL: tuple[str, ...] = (
        """CREATE TABLE IF NOT EXISTS wz_runs (
            id                  SERIAL PRIMARY KEY,
            config_key          TEXT NOT NULL UNIQUE,
            classifier_version  TEXT NOT NULL,
            wz_version          TEXT NOT NULL,
            judge_model         TEXT NOT NULL,
            thinking_budget     INTEGER NOT NULL DEFAULT 0,
            thinking_level      TEXT NOT NULL DEFAULT '',
            temperature         REAL NOT NULL DEFAULT 0,
            max_output_tokens   INTEGER NOT NULL DEFAULT 0,
            top_k               SMALLINT NOT NULL,
            execution_mode      TEXT NOT NULL DEFAULT 'interactive',
            variant             TEXT NOT NULL DEFAULT '',
            prompt_sha256       TEXT NOT NULL,
            catalog_sha256      TEXT NOT NULL DEFAULT '',
            embedding_space_key TEXT NOT NULL,
            index_sha256        TEXT NOT NULL,
            candidate_config    TEXT,
            judge_profile       TEXT,
            published           BOOLEAN NOT NULL DEFAULT FALSE,
            status              TEXT NOT NULL DEFAULT 'running',
            sites_coded         INT NOT NULL DEFAULT 0,
            sites_refused       INT NOT NULL DEFAULT 0,
            sites_failed        INT NOT NULL DEFAULT 0,
            sites_reused        INT NOT NULL DEFAULT 0,
            prompt_tokens       BIGINT NOT NULL DEFAULT 0,
            output_tokens       BIGINT NOT NULL DEFAULT 0,
            thinking_tokens     BIGINT NOT NULL DEFAULT 0,
            cached_tokens       BIGINT NOT NULL DEFAULT 0,
            embed_chars         BIGINT NOT NULL DEFAULT 0,
            cost_usd            NUMERIC(12,5) NOT NULL DEFAULT 0,
            contacts_prompt_tokens BIGINT,
            contacts_output_tokens BIGINT,
            contacts_cost_usd   NUMERIC(12,5),
            host                TEXT,
            notes               TEXT,
            created_at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            finished_at         TIMESTAMPTZ
        )""",
        """CREATE TABLE IF NOT EXISTS wz_site_results (
            website           TEXT NOT NULL,
            run_id            INT NOT NULL REFERENCES wz_runs(id) ON DELETE CASCADE,
            content_hash      TEXT NOT NULL,
            outcome           TEXT NOT NULL
                              CHECK (outcome IN ('coded', 'refused', 'error')),
            language          TEXT NOT NULL DEFAULT '',
            language_mismatch BOOLEAN NOT NULL DEFAULT FALSE,
            score_margin      REAL,
            evidence          TEXT,
            reasoning         TEXT,
            error             TEXT,
            attempts          SMALLINT NOT NULL DEFAULT 1,
            pending_hash      TEXT,
            pending_attempts  SMALLINT NOT NULL DEFAULT 0,
            pending_error     TEXT,
            prompt_tokens     INT NOT NULL DEFAULT 0,
            output_tokens     INT NOT NULL DEFAULT 0,
            thinking_tokens   INT NOT NULL DEFAULT 0,
            contacts          JSONB,
            contacts_applied_at TIMESTAMPTZ,
            classified_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            PRIMARY KEY (website, run_id)
        )""",
        "CREATE INDEX IF NOT EXISTS idx_wz_results_run "
        "ON wz_site_results(run_id)",
        "CREATE INDEX IF NOT EXISTS idx_wz_results_hash "
        "ON wz_site_results(run_id, content_hash) WHERE outcome <> 'error'",
        """CREATE TABLE IF NOT EXISTS wz_site_codes (
            website         TEXT NOT NULL,
            run_id          INT NOT NULL,
            rank            SMALLINT NOT NULL CHECK (rank BETWEEN 1 AND 4),
            code            TEXT NOT NULL,
            confidence      REAL,
            self_confidence TEXT,
            retriever_rank  SMALLINT,
            PRIMARY KEY (website, run_id, rank),
            FOREIGN KEY (website, run_id)
                REFERENCES wz_site_results(website, run_id) ON DELETE CASCADE
        )""",
        "CREATE INDEX IF NOT EXISTS idx_wz_codes_code ON wz_site_codes(code)",
        """CREATE TABLE IF NOT EXISTS wz_site_current (
            website TEXT PRIMARY KEY,
            run_id  INT NOT NULL,
            FOREIGN KEY (website, run_id)
                REFERENCES wz_site_results(website, run_id) ON DELETE CASCADE
        )""",
        "CREATE INDEX IF NOT EXISTS idx_wz_current_run "
        "ON wz_site_current(run_id)",
        """CREATE TABLE IF NOT EXISTS wz_retrieval_cache (
            website             TEXT NOT NULL,
            content_hash        TEXT NOT NULL,
            embedding_space_key TEXT NOT NULL,
            index_sha256        TEXT NOT NULL,
            candidates          JSONB NOT NULL,
            created_at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            PRIMARY KEY (website, embedding_space_key, index_sha256)
        )""",
        """CREATE TABLE IF NOT EXISTS wz_batch_jobs (
            id                  SERIAL PRIMARY KEY,
            run_id              INT NOT NULL REFERENCES wz_runs(id) ON DELETE CASCADE,
            display_name        TEXT NOT NULL UNIQUE,
            job_name            TEXT UNIQUE,
            input_file          TEXT,
            result_file         TEXT,
            results_path        TEXT,
            results_sha256      TEXT,
            state               TEXT NOT NULL DEFAULT 'preparing',
            request_count       INT NOT NULL DEFAULT 0,
            website_count       INT NOT NULL DEFAULT 0,
            worst_case_usd      NUMERIC(12,5) NOT NULL DEFAULT 0,
            estimated_usd       NUMERIC(12,5) NOT NULL DEFAULT 0,
            estimated_tokens    BIGINT,
            actual_usd          NUMERIC(12,5) NOT NULL DEFAULT 0,
            prompt_tokens       BIGINT NOT NULL DEFAULT 0,
            output_tokens       BIGINT NOT NULL DEFAULT 0,
            thinking_tokens     BIGINT NOT NULL DEFAULT 0,
            cached_tokens       BIGINT NOT NULL DEFAULT 0,
            error               TEXT,
            host                TEXT,
            task                TEXT,
            model               TEXT,
            prompt_sha256       TEXT,
            created_at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            submitted_at        TIMESTAMPTZ,
            completed_at        TIMESTAMPTZ,
            resolved_at         TIMESTAMPTZ,
            updated_at          TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )""",
        "CREATE INDEX IF NOT EXISTS idx_wz_batch_jobs_run "
        "ON wz_batch_jobs(run_id)",
        """CREATE TABLE IF NOT EXISTS wz_batch_requests (
            job_id              INT NOT NULL
                                REFERENCES wz_batch_jobs(id) ON DELETE CASCADE,
            website             TEXT NOT NULL,
            request_key         TEXT NOT NULL,
            is_primary          BOOLEAN NOT NULL,
            content_hash        TEXT NOT NULL,
            language            TEXT NOT NULL DEFAULT '',
            score_margin        REAL,
            candidates          JSONB NOT NULL,
            outcome             TEXT,
            resolved_at         TIMESTAMPTZ,
            PRIMARY KEY (job_id, website)
        )""",
        "CREATE INDEX IF NOT EXISTS idx_wz_batch_requests_key "
        "ON wz_batch_requests(job_id, request_key)",
        "CREATE INDEX IF NOT EXISTS idx_wz_batch_requests_open "
        "ON wz_batch_requests(website) WHERE resolved_at IS NULL",
        """CREATE TABLE IF NOT EXISTS wz_service (
            id                  SMALLINT PRIMARY KEY DEFAULT 1 CHECK (id = 1),
            desired             TEXT NOT NULL DEFAULT 'stop',
            selection           JSONB,
            budget_usd          NUMERIC(12,2),
            judge_profile       TEXT,
            requested_at        TIMESTAMPTZ,
            spent_usd           NUMERIC(12,5) NOT NULL DEFAULT 0,
            state               TEXT NOT NULL DEFAULT 'idle',
            pid                 INTEGER,
            host                TEXT,
            started_at          TIMESTAMPTZ,
            heartbeat_at        TIMESTAMPTZ,
            snapshot            JSONB,
            companies_updated   BIGINT NOT NULL DEFAULT 0,
            last_error          TEXT,
            updated_at          TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )""",
    )

    #: Columns added to a WZ table after copies of it already existed:
    #: ``(table, column, type)``. WZ_DDL creates those of the baseline; the
    #: Alembic revisions (0001, then 0002) and the export script add one an
    #: older copy lacks, after finding it missing in the catalogue. Nullable
    #: without a default: adding one rewrites nothing.
    _WZ_ADDED_COLUMNS: tuple[tuple[str, str, str], ...] = (
        ("wz_batch_jobs", "estimated_tokens", "BIGINT"),
        ("wz_runs", "candidate_config", "TEXT"),
        ("wz_site_results", "contacts", "JSONB"),
        ("wz_runs", "contacts_prompt_tokens", "BIGINT"),
        ("wz_runs", "contacts_output_tokens", "BIGINT"),
        ("wz_runs", "contacts_cost_usd", "NUMERIC(12,5)"),
        ("wz_batch_jobs", "task", "TEXT"),
        ("wz_batch_jobs", "model", "TEXT"),
        ("wz_batch_jobs", "prompt_sha256", "TEXT"),
        ("wz_site_results", "contacts_applied_at", "TIMESTAMPTZ"),
        ("wz_runs", "judge_profile", "TEXT"),
        # Alembic revision 0002: the fingerprint of the Gemini key that
        # created a batch job (``shared.llm.failover.key_fingerprint``).
        ("wz_batch_jobs", "key_fp", "TEXT"),
    )

    #: Codes a coded verdict may carry: one primary plus
    #: ``judge.MAX_SECONDARY_CODES`` (3) secondary codes, ranks 1 to 4.
    WZ_MAX_CODES = 4

    #: The rank check of wz_site_codes, widened from 1..3 to 1..4 on
    #: 2026-10-12 (three secondary codes). An older table gets it replaced by
    #: the Alembic baseline revision; NOT VALID, so no scan.
    _WZ_RANK_CHECK = "wz_site_codes_rank_check"

    #: Outcomes a wz_site_results row can hold.
    WZ_OUTCOMES: tuple[str, ...] = ("coded", "refused", "error")

    #: What a batch job asks: WZ verdicts, or Impressum contacts.
    WZ_JOB_TASKS: tuple[str, ...] = ("judge", "contacts")

    #: Outcomes of a contacts read, and of a contacts batch request.
    WZ_CONTACTS_OUTCOMES: tuple[str, ...] = ("read", "error")
    WZ_CONTACTS_BATCH_OUTCOMES: tuple[str, ...] = ("read", "error", "released")

    #: Failed contacts reads of one document before it is no longer queued.
    WZ_CONTACTS_MAX_ATTEMPTS = 3

    #: Statuses finish_wz_run accepts. 'running' is set by get_or_create_wz_run.
    WZ_FINISH_STATUSES: tuple[str, ...] = (
        "stopped", "completed", "quota_exhausted", "failed",
    )

    #: Default number of tries per site and document before an error sticks.
    WZ_MAX_ATTEMPTS = 3

    #: Key of the transaction-scoped advisory lock taken by every write that
    #: can move a wz_site_current pointer (store, publish, unpublish, delete,
    #: recompute). It serialises them across all connections and PCs, so a
    #: recompute never works from a snapshot that misses a concurrent store.
    #: 0x575A3235 spells "WZ25".
    _WZ_POINTER_LOCK = 0x575A3235
    #: The same key under a public name, for SQL written to apply elsewhere
    #: (``enrichment.wz_classifier.export``).
    WZ_POINTER_LOCK = _WZ_POINTER_LOCK

    #: How long a WZ write waits for any lock (the pointer lock or a row lock)
    #: before it gives up with :class:`WZBusyError`. Unbounded, a PC that
    #: crashed or went to sleep while holding the pointer lock stalled every
    #: other writer until TCP keepalive noticed, about two hours on Windows.
    #: The wait happens under ``write_lock``, so it also bounds how long
    #: other threads of this manager wait. Must exceed the slowest recompute.
    WZ_LOCK_TIMEOUT = "30s"

    #: How long a WZ write transaction may sit idle before the server ends the
    #: session and frees its locks. WZ writes never idle on purpose, so this
    #: only cuts off a client that stalled mid-transaction (crash, sleep).
    WZ_IDLE_TIMEOUT = "300s"

    class WZBusyError(RuntimeError):
        """A WZ write timed out waiting for a lock another session holds.

        Nothing was written and the operation can simply be retried. Usually
        another PC is publishing a run or storing a batch; if its session died
        mid-transaction, the server frees the lock within ``WZ_IDLE_TIMEOUT``.
        Reachable as ``database.wz.WZBusyError`` or ``wz.WZBusyError``.
        """

    #: Run settings that must be given to create a run.
    _WZ_RUN_REQUIRED: tuple[str, ...] = (
        "classifier_version", "wz_version", "judge_model", "top_k",
        "prompt_sha256", "embedding_space_key", "index_sha256",
    )
    #: Optional run fields and their defaults.
    _WZ_RUN_OPTIONAL: dict = {
        "thinking_budget": 0, "thinking_level": "", "temperature": 0.0,
        "max_output_tokens": 0, "execution_mode": "interactive", "variant": "",
        "catalog_sha256": "", "candidate_config": None, "judge_profile": None,
        "host": None, "notes": None,
    }
    #: Settings that define a configuration; compared when a run is resumed.
    _WZ_RUN_SETTINGS: tuple[str, ...] = _WZ_RUN_REQUIRED + (
        "thinking_budget", "thinking_level", "temperature", "max_output_tokens",
        "execution_mode", "variant", "catalog_sha256", "candidate_config",
        "judge_profile",
    )
    #: Counters add_wz_run_usage may increment.
    _WZ_USAGE_COLUMNS: tuple[str, ...] = (
        "sites_coded", "sites_refused", "sites_failed", "sites_reused",
        "prompt_tokens", "output_tokens", "thinking_tokens", "cached_tokens",
        "embed_chars", "cost_usd", "contacts_prompt_tokens",
        "contacts_output_tokens", "contacts_cost_usd",
    )
    #: Keys a result dict passed to store_wz_results may carry.
    _WZ_RESULT_KEYS = frozenset({
        "website", "content_hash", "outcome", "language", "language_mismatch",
        "score_margin", "evidence", "reasoning", "error", "prompt_tokens",
        "output_tokens", "thinking_tokens", "codes",
    })
    #: Keys one code dict of a result may carry.
    _WZ_CODE_KEYS = frozenset(
        {"code", "confidence", "self_confidence", "retriever_rank"}
    )

    @staticmethod
    def _wz_chunks(items: list, size: int) -> Iterator[list]:
        """Yield consecutive slices of *items*, each at most *size* long.

        Args:
            items: The list to split.
            size: Maximum slice length.

        Yields:
            Slices in order.
        """
        for start in range(0, len(items), size):
            yield items[start:start + size]

    @contextmanager
    def _wz_transaction(self, pointer_lock: bool = False) -> Generator[Cursor, None, None]:
        """One write transaction on the shared connection, under the write lock.

        Commits when the block finishes and rolls back on anything else, even
        a ``BaseException`` such as KeyboardInterrupt, which is re-raised. A
        transaction left open there kept the pointer lock, and the next
        unrelated commit on the connection persisted its half-written rows.

        Lock waits are bounded by :attr:`WZ_LOCK_TIMEOUT` and surface as
        :class:`WZBusyError`; :attr:`WZ_IDLE_TIMEOUT` lets the server end
        this session if the client stalls while holding the locks.

        Args:
            pointer_lock: Also take the advisory lock that serialises every
                write able to move a ``wz_site_current`` pointer.

        Yields:
            A cursor; closed afterwards.

        Raises:
            WZBusyError: A lock wait ran out; nothing was written.
        """
        with self._db.write_lock:
            cursor = self._db.connection.cursor()
            try:
                cursor.execute(
                    "SET LOCAL lock_timeout = %s", (self.WZ_LOCK_TIMEOUT,)
                )
                cursor.execute(
                    "SET LOCAL idle_in_transaction_session_timeout = %s",
                    (self.WZ_IDLE_TIMEOUT,),
                )
                if pointer_lock:
                    cursor.execute(
                        "SELECT pg_advisory_xact_lock(%s)",
                        (self._WZ_POINTER_LOCK,),
                    )
                yield cursor
                self._db.connection.commit()
            except BaseException as exc:
                try:
                    self._db.connection.rollback()
                except Exception:
                    pass
                if getattr(exc, "pgcode", None) == "55P03":  # lock_not_available
                    raise self.WZBusyError(
                        f"a WZ write waited {self.WZ_LOCK_TIMEOUT} for a lock "
                        "another session holds; nothing was written, retry"
                    ) from exc
                raise
            finally:
                cursor.close()

    def _wz_read(self, sql: str, params: tuple, dict_rows: bool = False) -> list:
        """Run one read under the write lock; roll back and re-raise on error.

        The lock keeps the read from interleaving with a write transaction of
        another thread on the same connection, and the rollback on error
        (including a ``BaseException`` such as KeyboardInterrupt) never lands
        in the middle of one.

        Args:
            sql: Statement with ``%s`` placeholders (always formatted, so a
                literal ``%`` must be written ``%%``).
            params: Bind parameters, possibly empty.
            dict_rows: Return dicts instead of tuples.

        Returns:
            All rows.
        """
        with self._db.write_lock:
            if dict_rows:
                cursor = self._db.connection.cursor(cursor_factory=RealDictCursor)
            else:
                cursor = self._db.connection.cursor()
            try:
                cursor.execute(sql, params)
                rows = cursor.fetchall()
            except BaseException:
                try:
                    self._db.connection.rollback()
                except Exception:
                    pass
                raise
            finally:
                cursor.close()
        return [dict(row) for row in rows] if dict_rows else list(rows)

    def _wz_scope_sql(self, scope: str) -> str:
        """Return a scope's predicate, ready for a statement with parameters.

        Args:
            scope: A key of ``database.wz.scope.SCOPES``.

        Returns:
            The predicate over ``companies c`` with ``%`` doubled. psycopg2
            formats every statement that has bind parameters, and an
            undoubled ``LIKE 'osm%'`` would not match silently, it would
            break the statement.

        Raises:
            ValueError: *scope* is not a known scope name.
        """
        from database.wz.scope import scope_sql

        return scope_sql(scope).replace("%", "%%")

    def _wz_selection_sql(self, selection) -> tuple[str, list]:
        """Return a selection's predicate over ``companies c`` and its parameters.

        Every selection is a non-empty website not flagged by
        ``JunkWebsiteValidator``, inside the selection's scope, narrowed by
        the AI Enricher tab's shared filter (:meth:`CampaignFilter.geo_filters`,
        the conditions the tab counts with) and, for a drawn sample, by its
        websites. Only the whitelisted scope is SQL text; everything else is
        a bind parameter.

        Args:
            selection: ``enrichment.wz_classifier.selection.WZSelection``.

        Returns:
            ``(predicate, params)``; ``%`` in the predicate is doubled.

        Raises:
            ValueError: The scope is not a known scope name.
        """
        parts = [
            self._wz_scope_sql(selection.scope),
            "c.website IS NOT NULL",
            "c.website <> ''",
            "COALESCE(c.junk_website, FALSE) = FALSE",
        ]
        geo, params = CampaignFilter.geo_filters(
            countries=list(selection.countries) or None,
            plz_list=list(selection.plz) or None,
            industry_tags=list(selection.industries) or None,
            source_tags=list(selection.sources) or None,
        )
        if geo:
            parts.append(f"({geo})")
        if selection.websites is not None:
            parts.append("c.website = ANY(%s)")
            params.append(list(selection.websites))
        return " AND ".join(parts), params

    def wz_tables_exist(self, with_added_columns: bool = False) -> bool:
        """Whether every WZ table exists, without creating any.

        Read-only commands use this to say "nothing classified here yet"
        instead of creating the schema as a side effect of a read.

        Reads ``pg_class`` rather than calling ``to_regclass``: reads leave
        the transaction open, and inside it ``to_regclass`` keeps answering
        from a negative catalog cache entry, so tables another session
        created meanwhile stayed invisible.

        Args:
            with_added_columns: Also require every column of
                :attr:`_WZ_ADDED_COLUMNS` and the widened rank check, which
                writers need and readers can do without.

        Returns:
            True when all tables of :attr:`WZ_DDL` exist (with those
            columns, if asked).
        """
        tables = re.findall(
            r"CREATE TABLE IF NOT EXISTS (\w+)", " ".join(self.WZ_DDL)
        )
        rows = self._wz_read(
            """
            SELECT count(DISTINCT c.relname)
            FROM pg_catalog.pg_class c
            JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
            WHERE c.relname = ANY(%s) AND c.relkind IN ('r', 'p')
              AND n.nspname = ANY(current_schemas(false))
            """,
            (tables,),
        )
        if int(rows[0][0]) != len(tables):
            return False
        if not with_added_columns:
            return True
        rows = self._wz_read(
            """
            SELECT count(*)
            FROM unnest(%s::text[], %s::text[]) AS t(tbl, col)
            JOIN pg_catalog.pg_class c ON c.relname = t.tbl
                 AND c.relkind IN ('r', 'p')
            JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
                 AND n.nspname = ANY(current_schemas(false))
            JOIN pg_catalog.pg_attribute a ON a.attrelid = c.oid
                 AND a.attname = t.col AND NOT a.attisdropped
            """,
            ([table for table, _, _ in self._WZ_ADDED_COLUMNS],
             [column for _, column, _ in self._WZ_ADDED_COLUMNS]),
        )
        if int(rows[0][0]) != len(self._WZ_ADDED_COLUMNS):
            return False
        rows = self._wz_read(
            "SELECT pg_get_constraintdef(c.oid) FROM pg_catalog.pg_constraint c "
            "JOIN pg_catalog.pg_class t ON t.oid = c.conrelid "
            "JOIN pg_catalog.pg_namespace n ON n.oid = t.relnamespace "
            "WHERE t.relname = 'wz_site_codes' AND c.conname = %s "
            "AND n.nspname = ANY(current_schemas(false))",
            (self._WZ_RANK_CHECK,),
        )
        return not any("<= 3" in row[0] for row in rows)


#: The error a WZ write raises when a lock wait runs out (see
#: :class:`WzStoreBase.WZBusyError`).
WZBusyError = WzStoreBase.WZBusyError
