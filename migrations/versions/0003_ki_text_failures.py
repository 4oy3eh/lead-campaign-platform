"""ki_text_failures: the days a firm got no letter text, per profile.

A firm whose AI letter text fails is not filed failed on its first bad day:
it stays sendable and is tried again on other days. Each failed day is one
row; on the third distinct day the firm is filed failed.
A sent mail deletes the firm's rows. The table is global with the profile id
in each row, like ``scheduled_campaigns``, so ``database/profile_tables.py``
is not involved.

The table is created only when the catalogue says it is missing, so a second
upgrade takes no lock on ``companies`` (the foreign key would need one).

Revision ID: 0003
Revises: 0002
Create Date: 2026-12-09
"""

from __future__ import annotations

import logging

from alembic import op

revision: str = "0003"
down_revision: str | None = "0002"
branch_labels: str | None = None
depends_on: str | None = None

logger = logging.getLogger(__name__)

#: How long the statement waits for the table lock (as in 0001).
LOCK_TIMEOUT = "10s"

#: The table this revision adds.
TABLE = "ki_text_failures"

#: The statements, for tests on a minimal schema (``test/revision_ddl.py``).
KI_TEXT_FAILURES_DDL: tuple[str, ...] = (
    f"""CREATE TABLE IF NOT EXISTS {TABLE} (
        profile_id  TEXT    NOT NULL,
        company_id  INTEGER NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
        day         DATE    NOT NULL,
        reason      TEXT,
        PRIMARY KEY (profile_id, company_id, day)
    )""",
)


def upgrade() -> None:
    """Create the table when it is missing; a database that has it gets no DDL."""
    cursor = op.get_bind().connection.dbapi_connection.cursor()
    try:
        cursor.execute(f"SET LOCAL lock_timeout = '{LOCK_TIMEOUT}'")
        cursor.execute("SELECT to_regclass(%s) IS NULL", (TABLE,))
        if cursor.fetchone()[0]:
            for statement in KI_TEXT_FAILURES_DDL:
                logger.info("0003: create %s", TABLE)
                cursor.execute(statement)
    finally:
        cursor.close()


def downgrade() -> None:
    """Not supported: revisions never drop.

    Raises:
        NotImplementedError: Always; restore a backup instead.
    """
    raise NotImplementedError("0003 never drops a table; restore a backup instead")
