"""wz_batch_jobs.key_fp: which Gemini key created a WZ batch job.

A Gemini batch job belongs to the project of the key that created it; with
several Gemini entries in the AI list, the poll must ask with that key. The
column holds the key's fingerprint (``shared.llm.failover.key_fingerprint``,
sha256, 12 hex), never the key. Old jobs have none: the poll tries the Gemini
entries in list order and records the one that has the job.

The column is added only when the catalogue says it is missing, so a second
upgrade takes no table lock. Nullable without a default: nothing is rewritten.

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-08
"""

from __future__ import annotations

import logging

from alembic import op

revision: str = "0002"
down_revision: str | None = "0001"
branch_labels: str | None = None
depends_on: str | None = None

logger = logging.getLogger(__name__)

#: How long the statement waits for the table lock (as in 0001).
LOCK_TIMEOUT = "10s"

#: ``(table, column, type)`` this revision adds; ``WzStore._WZ_ADDED_COLUMNS``
#: lists them after those of 0001.
WZ_ADDED_COLUMNS: tuple[tuple[str, str, str], ...] = (
    ("wz_batch_jobs", "key_fp", "TEXT"),
)

#: The statements, for tests on a minimal schema (``test/revision_ddl.py``).
WZ_KEY_FP_DDL: tuple[str, ...] = tuple(
    f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS {column} {sql_type}"
    for table, column, sql_type in WZ_ADDED_COLUMNS
)

_MISSING = (
    "SELECT to_regclass(%s) IS NOT NULL AND NOT EXISTS ("
    "SELECT 1 FROM pg_catalog.pg_attribute WHERE attrelid = to_regclass(%s) "
    "AND attname = %s AND NOT attisdropped)"
)


def upgrade() -> None:
    """Add each column that is missing; a database that has them gets no DDL."""
    cursor = op.get_bind().connection.dbapi_connection.cursor()
    try:
        cursor.execute(f"SET LOCAL lock_timeout = '{LOCK_TIMEOUT}'")
        for (table, column, _type), statement in zip(WZ_ADDED_COLUMNS, WZ_KEY_FP_DDL):
            cursor.execute(_MISSING, (table, table, column))
            if cursor.fetchone()[0]:
                logger.info("0002: %s", statement)
                cursor.execute(statement)
    finally:
        cursor.close()


def downgrade() -> None:
    """Not supported: revisions never drop.

    Raises:
        NotImplementedError: Always; restore a backup instead.
    """
    raise NotImplementedError("0002 never drops a column; restore a backup instead")
