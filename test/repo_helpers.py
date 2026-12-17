"""Small helpers shared by the real-PostgreSQL repository tests.

Used with the ``pg_core_db`` fixture (conftest.py). All data is synthetic:
``example.de`` / ``example.com`` domains and made-up firm names.
"""

from __future__ import annotations

from typing import Any

#: Profile UUIDs used across the repository tests.
PROFILE_A = "aaaaaaaa-1111-2222-3333-000000000001"
PROFILE_B = "bbbbbbbb-1111-2222-3333-000000000002"


def add_company(db: Any, name: str = "Muster GmbH", **fields: Any) -> int:
    """Insert one company and return its id.

    Args:
        db: A connected ``Database``.
        name: The firm name (the only NOT NULL column).
        **fields: Further ``companies`` columns, e.g. ``email``, ``website``.

    Returns:
        The new company id.
    """
    columns = ["name", *fields]
    placeholders = ", ".join(["%s"] * len(columns))
    with db.conn.cursor() as cur:
        cur.execute(
            f"INSERT INTO companies ({', '.join(columns)}) "
            f"VALUES ({placeholders}) RETURNING id",
            (name, *fields.values()),
        )
        company_id = cur.fetchone()[0]
    db.conn.commit()
    return company_id


def query(db: Any, sql: str, params: tuple = ()) -> list[tuple]:
    """Run one statement on the test connection and commit it.

    Args:
        db: A connected ``Database``.
        sql: The statement.
        params: Bind parameters.

    Returns:
        All rows as tuples; empty for a statement that returns none.
    """
    with db.conn.cursor() as cur:
        cur.execute(sql, params)
        rows = cur.fetchall() if cur.description else []
    db.conn.commit()
    return rows


def sent_log_rows(db: Any) -> set[tuple]:
    """Return ``sent_log`` as a set of (profile_key, channel, src_id, company_id, status).

    Args:
        db: A connected ``Database``.
    """
    return set(query(
        db, "SELECT profile_key, channel, src_id, company_id, status FROM sent_log"
    ))
