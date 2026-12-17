"""``database/profile_tables.py``: names, DDL and the runtime ensure, on real PG."""

from __future__ import annotations

import pytest

pytest.importorskip("psycopg2")

from database.profile_tables import (  # noqa: E402 - after the importorskip above
    profile_table_ddl,
    suffix,
    table_name,
)
from test.repo_helpers import PROFILE_A, PROFILE_B, add_company, query  # noqa: E402

#: Columns every per-profile ``emails_sent_<suffix>`` has today.
EMAIL_COLUMNS = {
    "id", "company_id", "message_id", "recipient_email", "recipient_name",
    "sent_at", "status", "error_message", "exported", "letter_date_1",
    "letter_date_2", "smtp_message_id", "followup_message_id",
    "provider_message_id", "ki_text", "pdf_count", "first_sent_at",
}


def _columns(db: object, table: str) -> set[str]:
    """Return the column names of *table*."""
    rows = query(
        db,
        "SELECT column_name FROM information_schema.columns WHERE table_name = %s",
        (table,),
    )
    return {row[0] for row in rows}


class TestNames:
    def test_suffix_sanitises(self) -> None:
        assert suffix("AAAA-11-bb") == "aaaa_11_bb"
        assert suffix("--") == "default"

    def test_table_name_with_and_without_profile(self) -> None:
        assert table_name("emails_sent", PROFILE_A) == f"emails_sent_{suffix(PROFILE_A)}"
        assert table_name("contact_forms_sent", None) == "contact_forms_sent"
        assert table_name("emails_sent", "") == "emails_sent"

    def test_ddl_names_both_tables(self) -> None:
        ddl = "\n".join(profile_table_ddl(PROFILE_A))
        assert f"CREATE TABLE IF NOT EXISTS emails_sent_{suffix(PROFILE_A)}" in ddl
        assert f"CREATE TABLE IF NOT EXISTS contact_forms_sent_{suffix(PROFILE_A)}" in ddl


class TestEnsure:
    def test_creates_both_tables_in_current_shape(self, pg_core_db) -> None:
        pg_core_db.profile_tables.ensure_profile_tables(PROFILE_A)
        emails = table_name("emails_sent", PROFILE_A)
        assert _columns(pg_core_db, emails) == EMAIL_COLUMNS
        assert _columns(pg_core_db, table_name("contact_forms_sent", PROFILE_A)) == {
            "id", "company_id", "message_id", "sent_at", "status", "error_message",
        }

    def test_idempotent(self, pg_core_db) -> None:
        pg_core_db.profile_tables.ensure_profile_tables(PROFILE_A)
        pg_core_db.profile_tables.ensure_profile_tables(PROFILE_A)
        assert _columns(pg_core_db, table_name("emails_sent", PROFILE_A)) == EMAIL_COLUMNS

    def test_old_table_catches_up_and_backfills_first_sent_at(self, pg_core_db) -> None:
        emails = table_name("emails_sent", PROFILE_A)
        company = add_company(pg_core_db)
        query(pg_core_db, f"CREATE TABLE {emails} (id SERIAL PRIMARY KEY, "
                          "company_id INTEGER, sent_at TIMESTAMP, status VARCHAR(50))")
        query(pg_core_db, f"INSERT INTO {emails} (company_id, sent_at, status) "
                          "VALUES (%s, '2026-01-02 03:04:05', 'sent_1')", (company,))
        pg_core_db.profile_tables.ensure_profile_tables(PROFILE_A)
        assert {"followup_message_id", "provider_message_id", "pdf_count",
                "first_sent_at"} <= _columns(pg_core_db, emails)
        rows = query(pg_core_db, f"SELECT first_sent_at = sent_at FROM {emails}")
        assert rows == [(True,)]


class TestListing:
    def test_lists_only_profile_tables_of_the_base(self, pg_core_db) -> None:
        assert pg_core_db.profile_tables.get_all_profile_table_names("emails_sent") == []
        for profile in (PROFILE_A, PROFILE_B):
            pg_core_db.profile_tables.ensure_profile_tables(profile)
        names = pg_core_db.profile_tables.get_all_profile_table_names("emails_sent")
        assert sorted(names) == sorted(
            table_name("emails_sent", p) for p in (PROFILE_A, PROFILE_B)
        )
        forms = pg_core_db.profile_tables.get_all_profile_table_names("contact_forms_sent")
        assert len(forms) == 2


class TestOrphanDefaultTables:
    def test_drops_only_the_default_tables(self, pg_core_db) -> None:
        for profile in ("default", PROFILE_A):
            pg_core_db.profile_tables.ensure_profile_tables(profile)
        pg_core_db.profile_tables.drop_orphan_default_tables()
        names = pg_core_db.profile_tables.get_all_profile_table_names("emails_sent")
        names += pg_core_db.profile_tables.get_all_profile_table_names("contact_forms_sent")
        assert sorted(names) == sorted(
            table_name(base, PROFILE_A) for base in ("emails_sent", "contact_forms_sent")
        )

    def test_nothing_to_drop_is_fine(self, pg_core_db) -> None:
        pg_core_db.profile_tables.drop_orphan_default_tables()
        assert pg_core_db.profile_tables.get_all_profile_table_names("emails_sent") == []
