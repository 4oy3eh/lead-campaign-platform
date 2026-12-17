"""``SentLogRepository`` (``db.sent_log``) on real PostgreSQL, no facade.

The end-to-end mirror paths of every writer stay in test_sent_log.py; this
file pins the repository's own public methods.
"""

from __future__ import annotations

import pytest

pytest.importorskip("psycopg2")

from database.profile_tables import suffix, table_name  # noqa: E402 - after the importorskip
from database.repositories.sent_log import SentLogRepository  # noqa: E402
from test.repo_helpers import (  # noqa: E402
    PROFILE_A,
    add_company,
    query,
    sent_log_rows,
)

KEY_A = suffix(PROFILE_A)


def _mirror(db: object, method: str, *args: object, **kwargs: object) -> None:
    """Call a ``mirror_*`` helper on a fresh cursor and commit, like a writer does."""
    with db.conn.cursor() as cur:
        getattr(db.sent_log, method)(cur, *args, **kwargs)
    db.conn.commit()


class TestProfileKey:
    def test_profile_uses_table_suffix(self) -> None:
        assert SentLogRepository.profile_key(PROFILE_A) == KEY_A

    def test_no_profile_is_base_key(self) -> None:
        assert SentLogRepository.profile_key(None) == SentLogRepository.BASE_KEY
        assert SentLogRepository.profile_key("") == "__base__"


class TestAvailable:
    def test_probe_finds_table_and_caches(self, pg_core_db) -> None:
        assert pg_core_db.sent_log.available() is True
        query(pg_core_db, "ALTER TABLE sent_log RENAME TO sent_log_away")
        try:
            assert pg_core_db.sent_log.available() is True  # cached
            fresh = SentLogRepository(pg_core_db)
            assert fresh.available() is False
        finally:
            query(pg_core_db, "ALTER TABLE sent_log_away RENAME TO sent_log")


class TestEnsureSentLog:
    def test_backfills_base_and_profile_tables(self, pg_core_db) -> None:
        company = add_company(pg_core_db)
        pg_core_db.profile_tables.ensure_profile_tables(PROFILE_A)
        emails = table_name("emails_sent", PROFILE_A)
        query(pg_core_db, f"INSERT INTO {emails} (company_id, status) VALUES (%s, 'sent_1')",
              (company,))
        query(pg_core_db, "INSERT INTO contact_forms_sent (company_id, status) "
                          "VALUES (%s, 'sent')", (company,))
        pg_core_db.sent_log.ensure_sent_log()
        assert sent_log_rows(pg_core_db) == {
            (KEY_A, "email", 1, company, "sent_1"),
            ("__base__", "form", 1, company, "sent"),
        }
        assert pg_core_db.sent_log.available() is True

    def test_heals_a_status_changed_behind_its_back(self, pg_core_db) -> None:
        company = add_company(pg_core_db)
        query(pg_core_db, "INSERT INTO emails_sent (company_id, status) VALUES (%s, 'sent_1')",
              (company,))
        pg_core_db.sent_log.ensure_sent_log()
        query(pg_core_db, "UPDATE emails_sent SET status = 'in_process'")
        pg_core_db.sent_log.ensure_sent_log()
        assert sent_log_rows(pg_core_db) == {("__base__", "email", 1, company, "in_process")}

    def test_failure_marks_unavailable(self, pg_core_db) -> None:
        query(pg_core_db, "ALTER TABLE sent_log RENAME TO sent_log_away")
        try:
            pg_core_db.sent_log.ensure_sent_log()
            assert pg_core_db.sent_log.available() is False
        finally:
            query(pg_core_db, "ALTER TABLE sent_log_away RENAME TO sent_log")


class TestMirrors:
    def test_upsert_inserts_then_updates(self, pg_core_db) -> None:
        company = add_company(pg_core_db)
        _mirror(pg_core_db, "mirror_upsert", PROFILE_A, "email", 7, company, "sent_1")
        _mirror(pg_core_db, "mirror_upsert", PROFILE_A, "email", 7, company, "sent_2")
        assert sent_log_rows(pg_core_db) == {(KEY_A, "email", 7, company, "sent_2")}

    def test_upsert_skips_rows_without_ids(self, pg_core_db) -> None:
        _mirror(pg_core_db, "mirror_upsert", PROFILE_A, "email", None, 1, "sent_1")
        assert sent_log_rows(pg_core_db) == set()

    def test_upsert_failure_keeps_the_transaction(self, pg_core_db) -> None:
        """A failing mirror rolls back to its savepoint; the caller's write survives."""
        company = add_company(pg_core_db)
        with pg_core_db.conn.cursor() as cur:
            cur.execute("UPDATE companies SET email = 'info@example.de'")
            pg_core_db.sent_log.mirror_upsert(cur, PROFILE_A, "email", 1, company, "x" * 60)
        pg_core_db.conn.commit()
        assert query(pg_core_db, "SELECT email FROM companies") == [("info@example.de",)]
        assert sent_log_rows(pg_core_db) == set()

    def test_status_narrows_by_old_status(self, pg_core_db) -> None:
        company = add_company(pg_core_db)
        _mirror(pg_core_db, "mirror_upsert", PROFILE_A, "email", 1, company, "failed")
        _mirror(pg_core_db, "mirror_upsert", PROFILE_A, "email", 2, company, "sent_1")
        _mirror(pg_core_db, "mirror_status", PROFILE_A, "email", "blocked",
                company_id=company, old_statuses=("failed", "sent"))
        assert sent_log_rows(pg_core_db) == {
            (KEY_A, "email", 1, company, "blocked"),
            (KEY_A, "email", 2, company, "sent_1"),
        }

    def test_delete_by_src_ids_and_by_companies(self, pg_core_db) -> None:
        first, second = add_company(pg_core_db), add_company(pg_core_db, "Beispiel AG")
        for src_id, company in ((1, first), (2, first), (3, second)):
            _mirror(pg_core_db, "mirror_upsert", PROFILE_A, "email", src_id, company, "sent_1")
        _mirror(pg_core_db, "mirror_delete", PROFILE_A, channel="email", src_ids=[1])
        _mirror(pg_core_db, "mirror_delete", PROFILE_A, src_ids=[])  # empty: no-op
        assert {row[2] for row in sent_log_rows(pg_core_db)} == {2, 3}
        _mirror(pg_core_db, "mirror_delete", PROFILE_A, company_ids=[second])
        assert {row[2] for row in sent_log_rows(pg_core_db)} == {2}
