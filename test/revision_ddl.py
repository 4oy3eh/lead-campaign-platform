"""The DDL of the Alembic revisions, for tests on a minimal schema.

Some PostgreSQL tests build only the tables they need (a few columns of
``companies``, no baseline) and add the app's own tables on top: the
scheduled tables, ``sent_log``, the site crawl cache, the WZ tables. They
take the statements from ``migrations/versions/0001_baseline.py`` (and the
groups of later revisions, e.g. ``WZ_KEY_FP_DDL`` of 0002,
``KI_TEXT_FAILURES_DDL`` of 0003), the text the
migration itself runs, so the tests and the real schema cannot drift.
"""

from __future__ import annotations

from functools import cache
from types import ModuleType

from alembic.script import ScriptDirectory

from database.migrate import MIGRATIONS_DIR


@cache
def revision_module(revision_id: str) -> ModuleType:
    """Return the loaded module of one revision.

    Args:
        revision_id: ``"0001"``, ``"0002"``, ...
    """
    return ScriptDirectory(str(MIGRATIONS_DIR)).get_revision(revision_id).module


def baseline_revision() -> ModuleType:
    """Return the loaded module of revision 0001.

    Returns:
        The revision module (``SCHEDULED_DDL``, ``SENT_LOG_DDL``, ...).
    """
    return revision_module("0001")


#: Revisions after the baseline whose statement groups tests may take.
LATER_REVISIONS = ("0002", "0003")


def create(conn, *groups: str) -> None:
    """Run statement groups of revision 0001 (or a later one) on *conn* and commit.

    Args:
        conn: An open psycopg2 connection.
        *groups: Names of a revision's statement tuples, e.g.
            ``"SCHEDULED_DDL"``, ``"SENT_LOG_DDL"``, ``"WZ_DDL"``,
            ``"WZ_KEY_FP_DDL"``, ``"KI_TEXT_FAILURES_DDL"``.
    """
    modules = [baseline_revision(), *(revision_module(rev) for rev in LATER_REVISIONS)]
    with conn.cursor() as cursor:
        for group in groups:
            module = next(module for module in modules if hasattr(module, group))
            for statement in getattr(module, group):
                cursor.execute(statement)
    conn.commit()
