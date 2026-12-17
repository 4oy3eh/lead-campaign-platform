"""Baseline: the schema of 2026-12-02.

An empty database (no ``companies`` table) gets ``database/schema/baseline.sql``,
a cleaned schema-only dump of production. Any other database is caught up
with the DDL the former database manager's ``connect(ensure_schema=True)``
ran on every start (``_ensure_indexes``, ``_ensure_first_sent_at`` for the base
``emails_sent``, ``ensure_scheduled_tables``, ``ensure_discovery_tables``,
``ensure_site_crawl_cache``, ``ensure_wz_tables``, the DDL of
``ensure_sent_log`` and ``ensure_company_watermark``). The statements are
copied verbatim; each runs only when the catalogue says its object is
missing, so on production, which the baseline was dumped from, this
revision executes no DDL and takes no table lock. Per-profile tables are not
touched: ``ensure_profile_tables`` still creates and extends them at runtime.

Revision ID: 0001
Revises:
Create Date: 2026-12-02
"""

from __future__ import annotations

import logging
import re
from pathlib import Path

from alembic import op

revision: str = "0001"
down_revision: str | None = None
branch_labels: str | None = None
depends_on: str | None = None

logger = logging.getLogger(__name__)

#: The base schema an empty database starts from.
BASELINE_SQL = Path(__file__).resolve().parents[2] / "database" / "schema" / "baseline.sql"

#: How long one catch-up statement waits for a table lock. A database that
#: needs DDL while another PC holds a conflicting lock fails the upgrade
#: fast; nothing is committed and the next start tries again.
LOCK_TIMEOUT = "10s"

# ---------------------------------------------------------------------------
# Catch-up DDL, moved verbatim from the former database manager's ensure_* steps
# ---------------------------------------------------------------------------

#: From the former ``_ensure_indexes``.
INDEX_DDL: tuple[str, ...] = (
            # Migration 009: cooldown stamp for the unified enricher
            "ALTER TABLE companies ADD COLUMN IF NOT EXISTS unified_checked_at TIMESTAMP",
            # Critical for NOT EXISTS self-join in get_companies_for_unified_enrichment
            "CREATE INDEX IF NOT EXISTS idx_companies_final_url ON companies (final_url) WHERE final_url IS NOT NULL",
            # website: GROUP BY c.website + the NOT EXISTS RHS (c2.final_url = c.website).
            # Its absence on a 1.27M-row PG made
            # get_companies_for_unified_enrichment scan/aggregate for hours.
            "CREATE INDEX IF NOT EXISTS idx_companies_website ON companies (website) WHERE website IS NOT NULL",
            "CREATE INDEX IF NOT EXISTS idx_companies_junk_website ON companies (junk_website)",
            # Functional index so LOWER(source) LIKE '...' can use an index scan
            "CREATE INDEX IF NOT EXISTS idx_companies_source_lower ON companies (LOWER(source))",
)

#: From the former ``_ensure_first_sent_at`` for the base ``emails_sent``
#: (the per-profile tables keep it in ``ensure_profile_tables``). The
#: backfill runs only together with the column, never on a later upgrade.
#: Without the table there is nothing to add: the old step failed there with
#: a warning and changed nothing, so this one skips it.
FIRST_SENT_AT_MISSING = (
    "SELECT to_regclass('emails_sent') IS NOT NULL "
    "AND NOT EXISTS (SELECT 1 FROM information_schema.columns "
    "WHERE table_name = 'emails_sent' AND column_name = 'first_sent_at')"
)
FIRST_SENT_AT_DDL: tuple[str, ...] = (
    "ALTER TABLE emails_sent ADD COLUMN IF NOT EXISTS "
    "first_sent_at TIMESTAMP WITHOUT TIME ZONE",
    "UPDATE emails_sent SET first_sent_at = sent_at WHERE first_sent_at IS NULL",
)

#: From the former ``ensure_scheduled_tables``.
SCHEDULED_DDL: tuple[str, ...] = (
            """CREATE TABLE IF NOT EXISTS scheduled_campaigns (
                id                  SERIAL PRIMARY KEY,
                profile_id          TEXT NOT NULL,
                profile_name        TEXT NOT NULL,
                name                TEXT NOT NULL,
                campaign_type       TEXT NOT NULL DEFAULT 'email',
                send_contact_forms  SMALLINT NOT NULL DEFAULT 0,
                scheduled_date      TEXT NOT NULL,
                time_start          TEXT NOT NULL,
                time_end            TEXT NOT NULL,
                status              TEXT NOT NULL DEFAULT 'pending',
                filter_params       TEXT,
                campaign_settings   TEXT,
                company_count       INTEGER NOT NULL DEFAULT 0,
                sent_count          INTEGER NOT NULL DEFAULT 0,
                failed_count        INTEGER NOT NULL DEFAULT 0,
                created_at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                started_at          TIMESTAMPTZ,
                completed_at        TIMESTAMPTZ,
                notes               TEXT,
                parent_id           INTEGER REFERENCES scheduled_campaigns(id),
                is_test             SMALLINT NOT NULL DEFAULT 0
            )""",
            "CREATE INDEX IF NOT EXISTS idx_sc_profile_id ON scheduled_campaigns(profile_id)",
            "CREATE INDEX IF NOT EXISTS idx_sc_status     ON scheduled_campaigns(status)",
            "CREATE INDEX IF NOT EXISTS idx_sc_date       ON scheduled_campaigns(scheduled_date)",
            """CREATE TABLE IF NOT EXISTS scheduled_campaign_companies (
                id                      SERIAL PRIMARY KEY,
                scheduled_campaign_id   INTEGER NOT NULL
                                        REFERENCES scheduled_campaigns(id) ON DELETE CASCADE,
                company_id              INTEGER NOT NULL REFERENCES companies(id),
                status                  TEXT NOT NULL DEFAULT 'reserved',
                error_message           TEXT,
                sent_at                 TIMESTAMPTZ,
                UNIQUE(scheduled_campaign_id, company_id)
            )""",
            "CREATE INDEX IF NOT EXISTS idx_scc_campaign_id ON scheduled_campaign_companies(scheduled_campaign_id)",
            "CREATE INDEX IF NOT EXISTS idx_scc_company_id  ON scheduled_campaign_companies(company_id)",
            "CREATE INDEX IF NOT EXISTS idx_scc_status      ON scheduled_campaign_companies(status)",
            """CREATE TABLE IF NOT EXISTS app_stats (
                stat_date TEXT NOT NULL,
                key       TEXT NOT NULL,
                value     INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (stat_date, key)
            )""",
            """CREATE TABLE IF NOT EXISTS scheduled_followups (
                id                  SERIAL PRIMARY KEY,
                campaign_id         INTEGER
                                    REFERENCES scheduled_campaigns(id) ON DELETE CASCADE,
                profile_id          TEXT NOT NULL,
                profile_name        TEXT NOT NULL,
                scheduled_date      TEXT NOT NULL,
                time_start          TEXT,
                delay_seconds       INTEGER,
                status              TEXT NOT NULL DEFAULT 'pending',
                imap_done           SMALLINT NOT NULL DEFAULT 0,
                sent_count          INTEGER NOT NULL DEFAULT 0,
                failed_count        INTEGER NOT NULL DEFAULT 0,
                email_sent_ids      TEXT,
                created_at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                started_at          TIMESTAMPTZ,
                completed_at        TIMESTAMPTZ
            )""",
            # Idempotent migration for existing tables
            "ALTER TABLE scheduled_campaigns ADD COLUMN IF NOT EXISTS is_test SMALLINT NOT NULL DEFAULT 0",
            # NOTE: never infer is_test from the campaign name. The flag is
            # written once at creation from the global Test Mode switch
            # (MainWindow.on_campaign_scheduled) and is the only source of
            # truth. A name-based backfill used to live here and kept
            # re-flagging production runs that merely had "test" in the name.
            """DO $$ BEGIN
                IF NOT EXISTS (
                    SELECT 1 FROM information_schema.columns
                    WHERE table_name='scheduled_followups' AND column_name='email_sent_ids'
                ) THEN
                    ALTER TABLE scheduled_followups ADD COLUMN email_sent_ids TEXT;
                END IF;
                IF NOT EXISTS (
                    SELECT 1 FROM information_schema.columns
                    WHERE table_name='scheduled_followups' AND column_name='time_start'
                ) THEN
                    ALTER TABLE scheduled_followups ADD COLUMN time_start TEXT;
                END IF;
                IF NOT EXISTS (
                    SELECT 1 FROM information_schema.columns
                    WHERE table_name='scheduled_followups' AND column_name='delay_seconds'
                ) THEN
                    ALTER TABLE scheduled_followups ADD COLUMN delay_seconds INTEGER;
                END IF;
                BEGIN
                    ALTER TABLE scheduled_followups ALTER COLUMN campaign_id DROP NOT NULL;
                EXCEPTION WHEN OTHERS THEN NULL;
                END;
            END $$""",
            "CREATE INDEX IF NOT EXISTS idx_sf_campaign_id ON scheduled_followups(campaign_id)",
            "CREATE INDEX IF NOT EXISTS idx_sf_status      ON scheduled_followups(status)",
            "CREATE INDEX IF NOT EXISTS idx_sf_date        ON scheduled_followups(scheduled_date)",
            # Why a followup failed (e.g. reply mailbox not set up) — shown in
            # the Scheduled tab so the user knows what to fix before Reschedule.
            "ALTER TABLE scheduled_followups ADD COLUMN IF NOT EXISTS last_error TEXT",
)

#: From the former ``ensure_discovery_tables``.
DISCOVERY_DDL: tuple[str, ...] = (
            """CREATE TABLE IF NOT EXISTS discovery_runs (
                id                    SERIAL PRIMARY KEY,
                profile_id            TEXT,
                query                 TEXT NOT NULL,
                refined_query         TEXT,
                source_tag            TEXT NOT NULL,
                requested_count       INTEGER NOT NULL DEFAULT 0,
                model                 TEXT,
                status                TEXT NOT NULL DEFAULT 'running',
                candidates_returned   INTEGER NOT NULL DEFAULT 0,
                saved_count           INTEGER NOT NULL DEFAULT 0,
                existing_count        INTEGER NOT NULL DEFAULT 0,
                rejected_count        INTEGER NOT NULL DEFAULT 0,
                tokens_in             INTEGER NOT NULL DEFAULT 0,
                tokens_out            INTEGER NOT NULL DEFAULT 0,
                llm_calls             INTEGER NOT NULL DEFAULT 0,
                error_message         TEXT,
                created_at            TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                completed_at          TIMESTAMPTZ
            )""",
            "CREATE INDEX IF NOT EXISTS idx_dr_status  ON discovery_runs(status)",
            "CREATE INDEX IF NOT EXISTS idx_dr_created ON discovery_runs(created_at)",
            """CREATE TABLE IF NOT EXISTS discovery_candidates (
                id            SERIAL PRIMARY KEY,
                run_id        INTEGER NOT NULL
                              REFERENCES discovery_runs(id) ON DELETE CASCADE,
                company_id    INTEGER REFERENCES companies(id) ON DELETE SET NULL,
                name          TEXT NOT NULL,
                url           TEXT,
                domain        TEXT NOT NULL,
                status        TEXT NOT NULL DEFAULT 'saved',
                approved      BOOLEAN NOT NULL DEFAULT TRUE,
                reject_reason TEXT,
                http_status   INTEGER,
                final_url     TEXT,
                created_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                UNIQUE (run_id, domain)
            )""",
            "CREATE INDEX IF NOT EXISTS idx_dc_run     ON discovery_candidates(run_id)",
            "CREATE INDEX IF NOT EXISTS idx_dc_company ON discovery_candidates(company_id)",
)

#: From the former ``ensure_site_crawl_cache``.
SITE_CRAWL_DDL: tuple[str, ...] = (
            """CREATE TABLE IF NOT EXISTS site_crawl_cache (
                website      TEXT PRIMARY KEY,
                final_url    TEXT,
                compact_doc  TEXT,
                content_hash TEXT,
                signal_score INTEGER NOT NULL DEFAULT 0,
                fetch_method TEXT,
                status       TEXT NOT NULL DEFAULT 'empty',
                fetched_at   TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )""",
            # Named idx_site_crawl_*, not idx_scc_*: index names are unique
            # per schema, and scheduled_campaign_companies already owns
            # idx_scc_status. CREATE INDEX IF NOT EXISTS matches on the name
            # alone, so the shorter prefix silently created nothing here and
            # left status unindexed.
            "CREATE INDEX IF NOT EXISTS idx_site_crawl_status "
            "ON site_crawl_cache(status)",
            "CREATE INDEX IF NOT EXISTS idx_site_crawl_fetched "
            "ON site_crawl_cache(fetched_at)",
            # Short-lived misnamed index from before that clash was found.
            "DROP INDEX IF EXISTS idx_scc_fetched",
)

#: The statements of ``WzStore.WZ_DDL`` (``database/wz/base.py``, run by the
#: former ``ensure_wz_tables``); test_wz_storage pins the two together.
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

#: ``WzStore._WZ_ADDED_COLUMNS``: ``(table, column, type)`` an
#: older copy of a WZ table lacks.
WZ_ADDED_COLUMNS: tuple[tuple[str, str, str], ...] = (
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
)

#: The statements ``ensure_wz_tables`` ran for :data:`WZ_ADDED_COLUMNS`.
WZ_ADDED_COLUMN_DDL: tuple[str, ...] = tuple(
    f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS {column} {sql_type}"
    for table, column, sql_type in WZ_ADDED_COLUMNS
)

#: From the former ``_WZ_RANK_CHECK_SQL``: ranks 1..3 widened to 1..4,
#: NOT VALID, so no scan.
WZ_RANK_CHECK_OUTDATED = (
    "SELECT EXISTS (SELECT 1 FROM pg_catalog.pg_constraint c "
    "WHERE c.conrelid = to_regclass('wz_site_codes') "
    "AND c.conname = 'wz_site_codes_rank_check' "
    "AND pg_get_constraintdef(c.oid) LIKE '%<= 3%')"
)
WZ_RANK_CHECK_DDL: tuple[str, ...] = (
        "ALTER TABLE wz_site_codes DROP CONSTRAINT IF EXISTS wz_site_codes_rank_check, "
        "ADD CONSTRAINT wz_site_codes_rank_check CHECK (rank BETWEEN 1 AND 4) NOT VALID",
)

#: The DDL of the former ``ensure_sent_log``. Its backfill is a runtime heal
#: and stays in ``SentLogRepository.ensure_sent_log``.
SENT_LOG_DDL: tuple[str, ...] = (
            """
                CREATE TABLE IF NOT EXISTS sent_log (
                    id          BIGSERIAL PRIMARY KEY,
                    profile_key TEXT NOT NULL,
                    channel     TEXT NOT NULL,
                    src_id      INTEGER NOT NULL,
                    company_id  INTEGER NOT NULL,
                    sent_at     TIMESTAMP WITHOUT TIME ZONE NOT NULL,
                    status      VARCHAR(50),
                    UNIQUE (profile_key, channel, src_id)
                )
            """,
                "CREATE INDEX IF NOT EXISTS idx_sent_log_profile "
                "ON sent_log(profile_key, company_id)",
                "CREATE INDEX IF NOT EXISTS idx_sent_log_company "
                "ON sent_log(company_id)",
)

#: From the former ``ensure_company_watermark``: the column and its index.
WATERMARK_DDL: tuple[str, ...] = (
                "ALTER TABLE companies ADD COLUMN IF NOT EXISTS "
                "updated_at TIMESTAMP WITHOUT TIME ZONE DEFAULT NOW()",
                "CREATE INDEX IF NOT EXISTS idx_companies_updated_at "
                "ON companies(updated_at)",
)

#: From the former ``ensure_company_watermark``: the touch trigger,
#: created together with its function when the trigger is missing.
WATERMARK_TRIGGER_MISSING = (
    "SELECT NOT EXISTS (SELECT 1 FROM pg_catalog.pg_trigger "
    "WHERE tgrelid = to_regclass('companies') "
    "AND tgname = 'trg_companies_touch_updated_at')"
)
WATERMARK_TRIGGER_DDL: tuple[str, ...] = (
            """
                CREATE OR REPLACE FUNCTION bafa_companies_touch_updated_at()
                RETURNS trigger AS $$
                BEGIN
                    NEW.updated_at = NOW();
                    RETURN NEW;
                END;
                $$ LANGUAGE plpgsql
            """,
                "DROP TRIGGER IF EXISTS trg_companies_touch_updated_at "
                "ON companies",
                "CREATE TRIGGER trg_companies_touch_updated_at "
                "BEFORE UPDATE ON companies FOR EACH ROW "
                "EXECUTE FUNCTION bafa_companies_touch_updated_at()",
)

#: The DO block of ``SCHEDULED_DDL``: column fixes of ``scheduled_followups``.
SCHEDULED_FOLLOWUP_FIXES = next(s for s in SCHEDULED_DDL if s.startswith("DO $$"))

#: Guards of statements whose object the catalogue cannot name by pattern.
#: True means "run it".
STATEMENT_GUARDS: dict[str, str] = {
    SCHEDULED_FOLLOWUP_FIXES: (
        "SELECT count(*) FILTER (WHERE a.attname IN "
        "('email_sent_ids', 'time_start', 'delay_seconds')) < 3 "
        "OR coalesce(bool_or(a.attname = 'campaign_id' AND a.attnotnull), false) "
        "FROM pg_catalog.pg_attribute a "
        "WHERE a.attrelid = to_regclass('scheduled_followups') "
        "AND a.attnum > 0 AND NOT a.attisdropped"
    ),
}

#: The catch-up in the order the former ``connect(ensure_schema=True)`` ran it:
#: ``(guard, statements)``. A guard gates the whole group; without one each
#: statement runs only when :func:`_needed` finds its object missing.
STEPS: tuple[tuple[str | None, tuple[str, ...]], ...] = (
    (None, INDEX_DDL),
    (FIRST_SENT_AT_MISSING, FIRST_SENT_AT_DDL),
    (None, SCHEDULED_DDL),
    (None, DISCOVERY_DDL),
    (None, SITE_CRAWL_DDL),
    (None, WZ_DDL),
    (None, WZ_ADDED_COLUMN_DDL),
    (WZ_RANK_CHECK_OUTDATED, WZ_RANK_CHECK_DDL),
    (None, SENT_LOG_DDL),
    (None, WATERMARK_DDL),
    (WATERMARK_TRIGGER_MISSING, WATERMARK_TRIGGER_DDL),
)

_CREATE = re.compile(r"\s*CREATE (?:TABLE|INDEX) IF NOT EXISTS (\w+)", re.IGNORECASE)
_ADD_COLUMN = re.compile(
    r"\s*ALTER TABLE (\w+) ADD COLUMN IF NOT EXISTS (\w+)", re.IGNORECASE
)
_DROP_INDEX = re.compile(r"\s*DROP INDEX IF EXISTS (\w+)", re.IGNORECASE)


def _ask(cursor, query: str, params: tuple = ()) -> bool:
    """Run a one-value catalogue query and return its truth.

    Args:
        cursor: psycopg2 cursor of the migration transaction.
        query: A ``SELECT`` returning one boolean (NULL counts as false).
        params: Bind parameters; without any, ``%`` in *query* is literal.

    Returns:
        The value as a bool.
    """
    if params:
        cursor.execute(query, params)
    else:
        cursor.execute(query)
    return bool(cursor.fetchone()[0])


def _needed(cursor, statement: str) -> bool:
    """Whether *statement* would change the schema.

    Args:
        cursor: psycopg2 cursor of the migration transaction.
        statement: A catch-up statement.

    Returns:
        True when the object it creates (or drops) is missing (or present).

    Raises:
        ValueError: The statement has neither a pattern nor a guard.
    """
    guard = STATEMENT_GUARDS.get(statement)
    if guard is not None:
        return _ask(cursor, guard)
    if match := _CREATE.match(statement):
        return _ask(cursor, "SELECT to_regclass(%s) IS NULL", (match.group(1),))
    if match := _ADD_COLUMN.match(statement):
        return _ask(
            cursor,
            "SELECT NOT EXISTS (SELECT 1 FROM pg_catalog.pg_attribute "
            "WHERE attrelid = to_regclass(%s) AND attname = %s "
            "AND NOT attisdropped)",
            match.groups(),
        )
    if match := _DROP_INDEX.match(statement):
        return _ask(cursor, "SELECT to_regclass(%s) IS NOT NULL", (match.group(1),))
    raise ValueError(f"0001 has no guard for: {statement[:60]}")


def _catch_up(cursor) -> int:
    """Run every missing piece of the catch-up DDL.

    Args:
        cursor: psycopg2 cursor of the migration transaction.

    Returns:
        How many statements ran.
    """
    cursor.execute(f"SET LOCAL lock_timeout = '{LOCK_TIMEOUT}'")
    applied = 0
    for guard, statements in STEPS:
        if guard is not None and not _ask(cursor, guard):
            continue
        for statement in statements:
            if guard is None and not _needed(cursor, statement):
                continue
            logger.info("0001 catch-up: %s", " ".join(statement.split())[:80])
            cursor.execute(statement)
            applied += 1
    return applied


def upgrade() -> None:
    """Create the base schema on an empty database, else catch an older one up."""
    cursor = op.get_bind().connection.dbapi_connection.cursor()
    try:
        cursor.execute("SELECT to_regclass('public.companies') IS NULL")
        if cursor.fetchone()[0]:
            logger.info("Empty database: creating the base schema from %s", BASELINE_SQL.name)
            cursor.execute(BASELINE_SQL.read_text(encoding="utf-8"))
            return
        applied = _catch_up(cursor)
        logger.info("0001: %d catch-up statement(s) applied", applied)
    finally:
        cursor.close()


def downgrade() -> None:
    """Not supported: the baseline has nothing before it.

    Raises:
        NotImplementedError: Always; restore a backup instead.
    """
    raise NotImplementedError("0001 is the baseline; restore a backup instead of downgrading")
