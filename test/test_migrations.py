"""Alembic migrations: database/migrate.py and migrations/versions/.

Against the PostgreSQL test server (conftest fixtures only):

1. An empty database upgraded to head has exactly the schema of
   ``database/schema/baseline.sql`` plus the later revisions (0002:
   ``wz_batch_jobs.key_fp``, 0003: ``ki_text_failures``, 0004: the touch
   function renamed) (columns, indexes, constraints, triggers, functions),
   and a second upgrade changes nothing; 0002, 0003 and 0004 run again on a
   database that has their objects change nothing either.
2. An older database (pieces the ``ensure_*`` steps used to add removed
   again) catches up to that same schema; ``first_sent_at`` is backfilled.
   Without a base ``emails_sent`` that step is skipped, the rest still runs.
3. A complete database without an Alembic stamp (production) gets the stamp
   and no DDL, even while other sessions hold write locks.
4. A revision this build does not know is left alone with a warning.
5. Two upgrades at once: the second waits for the migration lock, but at
   most ``MIGRATION_LOCK_WAIT`` (then ``MigrationInProgressError``, nothing
   changed). Every connection has a ``connect_timeout``.
6. A failing upgrade leaves the database as it was. A catch-up that runs
   out of its lock wait (an older app on another PC reads the table) is a
   ``DatabaseBusyError`` and changes nothing, the stamp included.
7. ``migrations/env.py`` refuses to run without a connection handed in.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable

import psycopg2
import pytest
from alembic import command
from alembic.script import ScriptDirectory

from shared.paths import get_resource_path
from database import migrate
from database.connection import DatabaseBusyError
from test.revision_ddl import baseline_revision, revision_module

BASELINE_SQL = baseline_revision().BASELINE_SQL
#: What the revisions after the baseline add to it (0002: wz_batch_jobs.key_fp,
#: 0003: ki_text_failures, 0004: the touch function's new name).
LATER_DDL = (*revision_module("0002").WZ_KEY_FP_DDL,
             *revision_module("0003").KI_TEXT_FAILURES_DDL,
             *revision_module("0004").TOUCH_FUNCTION_RENAME_DDL)
#: The touch function's name before and after revision 0004.
TOUCH_OLD = revision_module("0004").OLD_NAME
TOUCH_NEW = revision_module("0004").NEW_NAME

#: The schema as the catalogue sees it, ``alembic_version`` left out.
_SNAPSHOT_QUERIES = {
    "columns": """
        SELECT c.relname, a.attname, format_type(a.atttypid, a.atttypmod),
               a.attnotnull, pg_get_expr(d.adbin, d.adrelid)
        FROM pg_attribute a
        JOIN pg_class c ON c.oid = a.attrelid
        LEFT JOIN pg_attrdef d ON d.adrelid = a.attrelid AND d.adnum = a.attnum
        WHERE c.relnamespace = 'public'::regnamespace AND c.relkind IN ('r', 'p')
          AND a.attnum > 0 AND NOT a.attisdropped AND c.relname <> 'alembic_version'
    """,
    "indexes": """
        SELECT tablename, indexname, indexdef FROM pg_indexes
        WHERE schemaname = 'public' AND tablename <> 'alembic_version'
    """,
    "constraints": """
        SELECT conrelid::regclass::text, conname, pg_get_constraintdef(oid)
        FROM pg_constraint
        WHERE connamespace = 'public'::regnamespace
          AND conrelid::regclass::text <> 'alembic_version'
    """,
    "triggers": """
        SELECT tgrelid::regclass::text, tgname, pg_get_triggerdef(oid)
        FROM pg_trigger WHERE NOT tgisinternal
    """,
    "functions": """
        SELECT proname, pg_get_functiondef(oid) FROM pg_proc
        WHERE pronamespace = 'public'::regnamespace
    """,
}

#: Turns a baseline database into an older one: each statement removes
#: something one of the catch-up steps of revision 0001 adds.
_AGE_STATEMENTS = (
    "DROP TABLE sent_log",
    "ALTER TABLE emails_sent DROP COLUMN first_sent_at",
    "ALTER TABLE companies DROP COLUMN unified_checked_at",
    "DROP INDEX idx_companies_source_lower",
    "DROP INDEX idx_wz_codes_code",
    "ALTER TABLE wz_batch_jobs DROP COLUMN estimated_tokens, DROP COLUMN task, "
    "DROP COLUMN model, DROP COLUMN prompt_sha256",
    "ALTER TABLE wz_runs DROP COLUMN candidate_config, DROP COLUMN contacts_prompt_tokens, "
    "DROP COLUMN contacts_output_tokens, DROP COLUMN contacts_cost_usd, DROP COLUMN judge_profile",
    "ALTER TABLE wz_site_results DROP COLUMN contacts, DROP COLUMN contacts_applied_at",
    "ALTER TABLE wz_site_codes DROP CONSTRAINT wz_site_codes_rank_check, "
    "ADD CONSTRAINT wz_site_codes_rank_check CHECK (rank BETWEEN 1 AND 3)",
    "ALTER TABLE scheduled_followups DROP COLUMN last_error, DROP COLUMN delay_seconds, "
    "ALTER COLUMN campaign_id SET NOT NULL",
    "DROP TRIGGER trg_companies_touch_updated_at ON companies",
    f"DROP FUNCTION {TOUCH_NEW}()",
    "DROP TABLE discovery_candidates",
    "DROP INDEX idx_site_crawl_status",
    "CREATE INDEX idx_scc_fetched ON site_crawl_cache(fetched_at)",
    "DROP TABLE wz_service",
)


def _execute(params: dict, *statements: str) -> None:
    """Run statements in one committed transaction."""
    conn = psycopg2.connect(**params)
    try:
        with conn.cursor() as cur:
            for statement in statements:
                cur.execute(statement)
        conn.commit()
    finally:
        conn.close()


def _fetch(params: dict, query: str) -> list[tuple]:
    """Return all rows of one query."""
    conn = psycopg2.connect(**params)
    try:
        with conn.cursor() as cur:
            cur.execute(query)
            return cur.fetchall()
    finally:
        conn.close()


def _snapshot(params: dict) -> dict[str, set[tuple]]:
    """Return the database's schema as sets of catalogue rows."""
    return {name: set(_fetch(params, query)) for name, query in _SNAPSHOT_QUERIES.items()}


def _tables(params: dict) -> set[str]:
    """Return the names of the tables in ``public``."""
    rows = _fetch(params, "SELECT tablename FROM pg_tables WHERE schemaname = 'public'")
    return {row[0] for row in rows}


def _baseline_db(pg_database: Callable[[], dict]) -> dict:
    """Create a database at head without an Alembic stamp.

    Plain baseline.sql plus the DDL of the revisions after it, so the schema
    is complete (as production after every revision ran by hand).
    """
    params = pg_database()
    _execute(params, BASELINE_SQL.read_text(encoding="utf-8"), *LATER_DDL)
    return params


@pytest.fixture(scope="module")
def head() -> str:
    """The newest revision in migrations/versions/."""
    config = migrate._alembic_config(migrate.MIGRATIONS_DIR)
    return ScriptDirectory.from_config(config).get_current_head()


@pytest.fixture(scope="module")
def baseline_snapshot(pg_module_database: Callable[[], dict]) -> dict[str, set[tuple]]:
    """The schema at head: plain baseline.sql plus the later revisions' DDL."""
    return _snapshot(_baseline_db(pg_module_database))


def test_empty_database_upgrades_to_the_baseline(pg_database, baseline_snapshot, head):
    params = pg_database()
    # The path main.py passes, so a frozen build resolves it the same way.
    assert migrate.upgrade(params, get_resource_path("migrations")) == head
    assert _snapshot(params) == baseline_snapshot
    assert _fetch(params, "SELECT version_num FROM alembic_version") == [(head,)]

    assert migrate.upgrade(params) == head
    assert _snapshot(params) == baseline_snapshot


def test_older_database_catches_up_to_the_baseline(pg_database, baseline_snapshot, head):
    params = _baseline_db(pg_database)
    _execute(
        params,
        "INSERT INTO emails_sent (recipient_email, sent_at) "
        "VALUES ('info@muster.example', '2026-11-30 09:15')",
        *_AGE_STATEMENTS,
    )
    assert _snapshot(params) != baseline_snapshot

    assert migrate.upgrade(params) == head
    assert _snapshot(params) == baseline_snapshot
    rows = _fetch(params, "SELECT first_sent_at = sent_at FROM emails_sent")
    assert rows == [(True,)]


def test_a_database_without_base_emails_sent_catches_up_without_it(pg_database, head):
    # Only per-profile tables, as on a hand-built or very old database: the
    # catch-up of ``first_sent_at`` has nothing to add there either.
    params = _baseline_db(pg_database)
    age = [s for s in _AGE_STATEMENTS if "emails_sent" not in s]
    _execute(params, "DROP TABLE emails_sent CASCADE", *age)

    assert migrate.upgrade(params) == head
    tables = _tables(params)
    assert "emails_sent" not in tables
    # The steps after first_sent_at still ran.
    assert {"sent_log", "wz_service", "discovery_candidates"} <= tables


def test_complete_database_gets_no_ddl_while_others_write(pg_database, baseline_snapshot, head):
    params = _baseline_db(pg_database)
    writer = psycopg2.connect(**params)
    try:
        with writer.cursor() as cur:
            # An open write on every table the catch-up could alter: any DDL
            # there would wait out its lock_timeout and fail the upgrade.
            cur.execute(
                "LOCK TABLE companies, emails_sent, scheduled_campaigns, scheduled_followups, "
                "site_crawl_cache, sent_log, wz_runs, wz_site_codes, wz_batch_jobs "
                "IN ROW EXCLUSIVE MODE"
            )
            assert migrate.upgrade(params) == head
    finally:
        writer.rollback()
        writer.close()
    assert _snapshot(params) == baseline_snapshot


def test_revision_0002_adds_the_key_fingerprint_once(pg_database, baseline_snapshot, head):
    """A database at 0001 gets wz_batch_jobs.key_fp; running 0002 again changes nothing."""
    params = pg_database()
    migrate.upgrade(params)
    _execute(params, "ALTER TABLE wz_batch_jobs DROP COLUMN key_fp",
             "UPDATE alembic_version SET version_num = '0001'")
    assert _snapshot(params) != baseline_snapshot

    assert migrate.upgrade(params) == head
    assert _snapshot(params) == baseline_snapshot
    _execute(params, "UPDATE alembic_version SET version_num = '0001'")
    assert migrate.upgrade(params) == head
    assert _snapshot(params) == baseline_snapshot


def test_revision_0003_creates_the_ki_text_failures_table_once(
    pg_database, baseline_snapshot, head
):
    """A database at 0002 gets ki_text_failures; running 0003 again changes nothing."""
    params = pg_database()
    migrate.upgrade(params)
    _execute(params, "DROP TABLE ki_text_failures",
             "UPDATE alembic_version SET version_num = '0002'")
    assert "ki_text_failures" not in _tables(params)

    assert migrate.upgrade(params) == head
    assert _snapshot(params) == baseline_snapshot
    _execute(params, "INSERT INTO companies (name) VALUES ('Muster GmbH')",
             "INSERT INTO ki_text_failures (profile_id, company_id, day, reason) "
             "VALUES ('p-1', 1, '2026-12-09', 'WEBSITE_FETCH_FAILED (1001)')",
             "UPDATE alembic_version SET version_num = '0002'")
    assert migrate.upgrade(params) == head
    assert _snapshot(params) == baseline_snapshot
    assert _fetch(params, "SELECT profile_id, company_id FROM ki_text_failures") == [("p-1", 1)]


def test_a_deleted_company_takes_its_ki_text_failures_along(pg_database):
    params = pg_database()
    migrate.upgrade(params)
    _execute(params, "INSERT INTO companies (name) VALUES ('Muster GmbH')",
             "INSERT INTO ki_text_failures (profile_id, company_id, day) "
             "VALUES ('p-1', 1, '2026-12-09')",
             "DELETE FROM companies")
    assert _fetch(params, "SELECT COUNT(*) FROM ki_text_failures") == [(0,)]


def test_revision_0004_renames_the_touch_function_once(pg_database, baseline_snapshot, head):
    """A database at 0003 gets the new function name; running 0004 again changes nothing."""
    params = pg_database()
    migrate.upgrade(params)
    _execute(params, f"ALTER FUNCTION {TOUCH_NEW}() RENAME TO {TOUCH_OLD}",
             "UPDATE alembic_version SET version_num = '0003'")
    assert _snapshot(params) != baseline_snapshot

    assert migrate.upgrade(params) == head
    assert _snapshot(params) == baseline_snapshot
    _execute(params, "UPDATE alembic_version SET version_num = '0003'")
    assert migrate.upgrade(params) == head
    assert _snapshot(params) == baseline_snapshot


def test_the_renamed_touch_function_still_stamps_updated_at(pg_database):
    params = pg_database()
    migrate.upgrade(params)
    _execute(params, "INSERT INTO companies (name, updated_at) "
                     "VALUES ('Muster GmbH', '2020-01-01')",
             "UPDATE companies SET name = 'Muster AG'")
    assert _fetch(params, "SELECT updated_at > '2020-01-02' FROM companies") == [(True,)]


def test_unknown_revision_is_left_alone(pg_database, caplog):
    params = pg_database()
    migrate.upgrade(params)
    _execute(params, "UPDATE alembic_version SET version_num = 'ffff_from_a_newer_app'")
    before = _snapshot(params)

    with caplog.at_level(logging.WARNING, logger="database.migrate"):
        assert migrate.upgrade(params) == "ffff_from_a_newer_app"
    assert "ffff_from_a_newer_app" in caplog.text
    assert _snapshot(params) == before
    assert _fetch(params, "SELECT version_num FROM alembic_version") == [("ffff_from_a_newer_app",)]


def test_concurrent_upgrade_waits_for_the_migration_lock(pg_database, head):
    params = pg_database()
    holder = psycopg2.connect(**params)
    results: list[str | None] = []
    try:
        with holder.cursor() as cur:
            cur.execute("SELECT pg_advisory_xact_lock(%s)", (migrate.MIGRATION_LOCK,))
        waiter = threading.Thread(target=lambda: results.append(migrate.upgrade(params)))
        waiter.start()
        waiter.join(timeout=1.5)
        assert waiter.is_alive(), "upgrade did not wait for the migration lock"
        assert "companies" not in _tables(params)
    finally:
        holder.rollback()
        holder.close()
    waiter.join(timeout=30)
    assert not waiter.is_alive()
    assert results == [head]
    assert "companies" in _tables(params)


def test_failing_upgrade_changes_nothing(pg_database):
    params = pg_database()
    # Not empty, so not the baseline; too old for the catch-up indexes.
    _execute(params, "CREATE TABLE companies (id SERIAL PRIMARY KEY, name TEXT)")

    with pytest.raises(psycopg2.Error):
        migrate.upgrade(params)
    assert _tables(params) == {"companies"}
    columns = _fetch(
        params,
        "SELECT column_name FROM information_schema.columns WHERE table_name = 'companies'",
    )
    assert {row[0] for row in columns} == {"id", "name"}


def test_a_catch_up_blocked_by_another_session_is_busy_and_changes_nothing(pg_database):
    params = _baseline_db(pg_database)
    _execute(params, "ALTER TABLE companies DROP COLUMN unified_checked_at")
    reader = psycopg2.connect(**params)
    try:
        with reader.cursor() as cur:
            # The idle main connection of an older app: ACCESS SHARE on
            # companies until its transaction ends, which blocks the ALTER.
            cur.execute("SELECT count(*) FROM companies")
        with pytest.raises(DatabaseBusyError) as caught:
            migrate.upgrade(params)
        assert caught.value.__cause__ is not None
    finally:
        reader.rollback()
        reader.close()
    assert "alembic_version" not in _tables(params)
    columns = _fetch(
        params,
        "SELECT 1 FROM information_schema.columns "
        "WHERE table_name = 'companies' AND column_name = 'unified_checked_at'",
    )
    assert columns == []


def test_a_migration_lock_held_too_long_is_in_progress(pg_database, monkeypatch):
    monkeypatch.setattr(migrate, "MIGRATION_LOCK_WAIT", "300ms")
    params = pg_database()
    holder = psycopg2.connect(**params)
    outcome: list[BaseException | str | None] = []

    def _upgrade() -> None:
        try:
            outcome.append(migrate.upgrade(params))
        except BaseException as exc:  # handed to the test thread below
            outcome.append(exc)

    try:
        with holder.cursor() as cur:
            cur.execute("SELECT pg_advisory_xact_lock(%s)", (migrate.MIGRATION_LOCK,))
        waiter = threading.Thread(target=_upgrade)
        waiter.start()
        waiter.join(timeout=10)
        assert not waiter.is_alive(), "upgrade waited for the migration lock without bound"
    finally:
        holder.rollback()
        holder.close()
        waiter.join(timeout=30)
    assert len(outcome) == 1
    assert isinstance(outcome[0], migrate.MigrationInProgressError)
    assert isinstance(outcome[0], DatabaseBusyError)
    assert "companies" not in _tables(params)


def test_every_connection_has_a_connect_timeout(pg_database, monkeypatch):
    params = pg_database()
    calls: list[dict] = []
    real_connect = psycopg2.connect

    def _spy(*args, **kwargs):
        calls.append(kwargs)
        return real_connect(*args, **kwargs)

    monkeypatch.setattr(psycopg2, "connect", _spy)
    db = migrate.connect_migrated(params)
    try:
        assert db.config["connect_timeout"] == migrate.CONNECT_TIMEOUT
    finally:
        db.disconnect()
    assert len(calls) >= 3  # probe, upgrade, main connection
    assert all(call.get("connect_timeout") == migrate.CONNECT_TIMEOUT for call in calls)
    assert "connect_timeout" not in params


def test_only_the_main_connection_runs_the_startup_heal(pg_database, monkeypatch):
    from database.connection import Database
    from database.repositories.sent_log import SentLogRepository

    healed: list[object] = []
    monkeypatch.setattr(SentLogRepository, "ensure_sent_log",
                        lambda repository: healed.append(repository))
    db = migrate.connect_migrated(pg_database())
    worker = Database(db.config)
    try:
        assert healed == [db.sent_log]
        assert worker.connect(quiet=True)
        assert healed == [db.sent_log]  # a worker connection never heals
    finally:
        worker.disconnect()
        db.disconnect()


def test_env_refuses_to_run_without_a_connection():
    config = migrate._alembic_config(migrate.MIGRATIONS_DIR)
    with pytest.raises(RuntimeError, match="database.migrate.upgrade"):
        command.upgrade(config, "head")
