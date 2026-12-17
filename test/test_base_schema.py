"""The base schema: database/schema/baseline.sql, applied by revision 0001.

A new, empty PostgreSQL database gets every table the app reads from
``database.migrate.upgrade()``; how older databases catch up is covered in
test_migrations.py. The file pins at the top run without a server.
"""
from __future__ import annotations

import re

from database.migrate import upgrade
from database.connection import Database
from test.revision_ddl import baseline_revision

BASELINE_SQL = baseline_revision().BASELINE_SQL

#: Tables the app reads that only the baseline creates (no catch-up step of revision 0001 does).
BASE_TABLES = {"companies", "contact_forms", "emails_sent", "contact_forms_sent"}


def _tables(manager: Database) -> set[str]:
    cur = manager.conn.cursor()
    cur.execute("SELECT tablename FROM pg_tables WHERE schemaname = 'public'")
    names = {row[0] for row in cur.fetchall()}
    manager.conn.commit()
    cur.close()
    return names


# ---------------------------------------------------------------------------
# The file itself
# ---------------------------------------------------------------------------

def test_baseline_is_plain_sql_without_pg_dump_session_lines():
    text = BASELINE_SQL.read_text(encoding="utf-8")
    assert "\\restrict" not in text and "\\unrestrict" not in text
    assert "set_config('search_path'" not in text
    assert "INSERT INTO" not in text and "COPY " not in text


def test_baseline_holds_no_per_profile_or_legacy_tables():
    created = set(re.findall(r"CREATE TABLE public\.(\w+)", BASELINE_SQL.read_text(encoding="utf-8")))
    assert BASE_TABLES <= created
    assert not {name for name in created if re.search(r"_sent_\w", name)}
    assert not created & {"campaigns", "emails", "settings", "contact_form_messages", "companies_test"}


# ---------------------------------------------------------------------------
# Against PostgreSQL
# ---------------------------------------------------------------------------

def test_upgrade_on_an_empty_database_builds_a_working_schema(pg_database):
    params = pg_database()
    upgrade(params)
    manager = Database(params)
    assert manager.connect()
    assert BASE_TABLES | {"sent_log", "scheduled_campaigns", "wz_runs", "site_crawl_cache"} <= _tables(manager)

    manager.profile_tables.ensure_profile_tables("11111111-aaaa-bbbb-cccc-000000000001")
    cur = manager.conn.cursor()
    cur.execute(
        "INSERT INTO companies (name, website, email) VALUES (%s, %s, %s) RETURNING id",
        ("Muster GmbH", "https://muster.example", "info@muster.example"),
    )
    company_id = cur.fetchone()[0]
    cur.execute(
        "INSERT INTO contact_forms (company_id, website, status) VALUES (%s, %s, 'ready')",
        (company_id, "https://muster.example"),
    )
    manager.conn.commit()
    cur.close()
    manager.disconnect()
