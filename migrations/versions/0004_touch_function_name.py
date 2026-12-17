"""Neutral name for the companies touch function.

The ``updated_at`` touch trigger of ``companies`` calls a function whose name
still carried an old product prefix. This revision renames it to
``companies_touch_updated_at``. The trigger references the function by OID,
so it keeps working without being touched.

``database/schema/baseline.sql`` and revision 0001 keep the old name: the
baseline is a frozen dump and a merged revision is never edited. A fresh
database gets the old name from 0001 and the new one from here.

The rename runs only when the old function exists and the new one does not,
so a second upgrade changes nothing.

Revision ID: 0004
Revises: 0003
Create Date: 2026-12-12
"""

from __future__ import annotations

import logging

from alembic import op

revision: str = "0004"
down_revision: str | None = "0003"
branch_labels: str | None = None
depends_on: str | None = None

logger = logging.getLogger(__name__)

#: How long the statement waits for a lock (as in 0001).
LOCK_TIMEOUT = "10s"

#: The function's name before and after this revision.
OLD_NAME = "bafa_companies_touch_updated_at"
NEW_NAME = "companies_touch_updated_at"

#: True when the rename is still to be done.
RENAME_NEEDED = (
    f"SELECT to_regprocedure('public.{OLD_NAME}()') IS NOT NULL "
    f"AND to_regprocedure('public.{NEW_NAME}()') IS NULL"
)

#: The statements, for tests on a baseline schema (``test/revision_ddl.py``).
TOUCH_FUNCTION_RENAME_DDL: tuple[str, ...] = (
    f"ALTER FUNCTION public.{OLD_NAME}() RENAME TO {NEW_NAME}",
)


def upgrade() -> None:
    """Rename the function when the old name is there and the new one is not."""
    cursor = op.get_bind().connection.dbapi_connection.cursor()
    try:
        cursor.execute(f"SET LOCAL lock_timeout = '{LOCK_TIMEOUT}'")
        cursor.execute(RENAME_NEEDED)
        if cursor.fetchone()[0]:
            for statement in TOUCH_FUNCTION_RENAME_DDL:
                logger.info("0004: rename %s to %s", OLD_NAME, NEW_NAME)
                cursor.execute(statement)
    finally:
        cursor.close()


def downgrade() -> None:
    """Not supported: revisions only go forward.

    Raises:
        NotImplementedError: Always; restore a backup instead.
    """
    raise NotImplementedError("0004 is not reversible; restore a backup instead")
