"""Per-profile tracking tables: their names, their DDL, the runtime ensure.

Every sender profile has its own ``emails_sent_<suffix>`` and
``contact_forms_sent_<suffix>``, where the suffix is the profile's UUID
sanitised for an identifier. This module is the only place that builds those
names or their DDL; a column change to them is an Alembic revision that loops
over the existing tables AND an edit of :func:`profile_table_ddl` here.
"""

from __future__ import annotations

import logging
import re
from typing import TYPE_CHECKING, Optional

if TYPE_CHECKING:
    from database.connection import Database

logger = logging.getLogger(__name__)


def suffix(profile: str) -> str:
    """Return the identifier-safe suffix of a profile's tables.

    Args:
        profile: Profile UUID (legacy installs: a display name).

    Returns:
        Lower-case ``[a-z0-9_]`` text without leading or trailing ``_``;
        ``"default"`` when nothing is left.
    """
    return re.sub(r'[^a-z0-9]', '_', profile.lower()).strip('_') or 'default'


def table_name(base: str, profile: Optional[str]) -> str:
    """Return the per-profile table name, e.g. ``emails_sent_<suffix>``.

    Args:
        base: ``"emails_sent"`` or ``"contact_forms_sent"``.
        profile: Profile UUID; None or empty means the legacy base table.

    Returns:
        ``<base>_<suffix>``, or *base* itself without a profile.
    """
    if profile:
        return f"{base}_{suffix(profile)}"
    return base


def profile_table_ddl(profile_name: str) -> list[str]:
    """Return the idempotent DDL of one profile's two tables, current shape.

    Args:
        profile_name: Profile UUID.

    Returns:
        ``CREATE TABLE/INDEX IF NOT EXISTS`` and ``ADD COLUMN IF NOT EXISTS``
        statements, in order.
    """
    safe = suffix(profile_name)
    emails_tbl = f"emails_sent_{safe}"
    forms_tbl = f"contact_forms_sent_{safe}"

    return [
        f"""CREATE TABLE IF NOT EXISTS {emails_tbl} (
            id                  SERIAL PRIMARY KEY,
            company_id          INTEGER REFERENCES companies(id),
            message_id          INTEGER,
            recipient_email     VARCHAR(255),
            recipient_name      VARCHAR(255),
            sent_at             TIMESTAMP WITHOUT TIME ZONE DEFAULT NOW(),
            status              VARCHAR(50),
            error_message       TEXT,
            exported            BOOLEAN DEFAULT FALSE,
            letter_date_1       TEXT,
            letter_date_2       TEXT,
            smtp_message_id     VARCHAR(255),
            followup_message_id VARCHAR(255),
            provider_message_id VARCHAR(255),
            ki_text             TEXT,
            pdf_count           INTEGER DEFAULT 2,
            first_sent_at       TIMESTAMP WITHOUT TIME ZONE
        )""",
        f"ALTER TABLE {emails_tbl} ADD COLUMN IF NOT EXISTS followup_message_id VARCHAR(255)",
        # The id Amazon SES assigned, which is NOT the Message-ID we
        # generated: SES overwrites that header. Its bounce and complaint
        # events key on this value and nothing else, so a send made before
        # the column existed can never be reconciled with them.
        f"ALTER TABLE {emails_tbl} ADD COLUMN IF NOT EXISTS provider_message_id VARCHAR(255)",
        f"ALTER TABLE {emails_tbl} ADD COLUMN IF NOT EXISTS pdf_count INTEGER DEFAULT 2",
        f"CREATE INDEX IF NOT EXISTS idx_{emails_tbl}_company ON {emails_tbl}(company_id)",
        f"CREATE INDEX IF NOT EXISTS idx_{emails_tbl}_date    ON {emails_tbl}(sent_at)",
        f"CREATE INDEX IF NOT EXISTS idx_{emails_tbl}_status  ON {emails_tbl}(status)",
        f"""CREATE TABLE IF NOT EXISTS {forms_tbl} (
            id            SERIAL PRIMARY KEY,
            company_id    INTEGER REFERENCES companies(id),
            message_id    INTEGER,
            sent_at       TIMESTAMP WITHOUT TIME ZONE DEFAULT NOW(),
            status        VARCHAR(50),
            error_message TEXT
        )""",
        f"CREATE INDEX IF NOT EXISTS idx_{forms_tbl}_company ON {forms_tbl}(company_id)",
        f"CREATE INDEX IF NOT EXISTS idx_{forms_tbl}_date    ON {forms_tbl}(sent_at)",
        f"CREATE INDEX IF NOT EXISTS idx_{forms_tbl}_status  ON {forms_tbl}(status)",
    ]


class ProfileTables:
    """Lists and creates the per-profile tables on a :class:`Database`.

    Reached as ``db.profile_tables``. Holds no state besides the database.
    """

    def __init__(self, db: Database) -> None:
        """Bind to a database.

        Args:
            db: The connection owner; ``db.connection`` is read on every call.
        """
        self._db = db

    def get_all_profile_table_names(self, base: str) -> list[str]:
        """Return all existing tables whose names start with '{base}_'.

        Queries pg_catalog.pg_tables (much faster than information_schema view)
        for cross-profile UNION query building. Called on every profile switch,
        so latency here directly affects perceived UI responsiveness.

        Args:
            base: Table prefix, e.g. 'emails_sent' or 'contact_forms_sent'.

        Returns:
            List of matching table names; empty on error.
        """
        try:
            cursor = self._db.connection.cursor()
            cursor.execute(
                "SELECT tablename FROM pg_catalog.pg_tables "
                "WHERE schemaname = 'public' AND tablename LIKE %s",
                (f"{base}_%",),
            )
            rows = cursor.fetchall()
            return [row[0] for row in rows] if rows else []
        except Exception:
            return []

    def _ensure_first_sent_at(self, tbl: str) -> None:
        """Add ``first_sent_at`` to *tbl* and backfill it, exactly once.

        ``mark_followup_sent`` moves ``sent_at`` to the followup's time, which
        left the reply check unable to look further back than that followup —
        a reply that arrived before it (and was missed, e.g. while the reply
        mailbox was still misconfigured) could never be found again. This
        column keeps the day email_1 went out.

        The column is looked up in the catalogue first so the backfill UPDATE
        runs on the migration, not on every call.

        Args:
            tbl: Table to migrate (base or per-profile ``emails_sent``).
        """
        cursor = self._db.connection.cursor()
        try:
            cursor.execute(
                "SELECT 1 FROM information_schema.columns "
                "WHERE table_name = %s AND column_name = 'first_sent_at'",
                (tbl,),
            )
            if cursor.fetchone():
                return
            cursor.execute("SET LOCAL lock_timeout = '10s'")
            cursor.execute(
                f"ALTER TABLE {tbl} ADD COLUMN IF NOT EXISTS "
                f"first_sent_at TIMESTAMP WITHOUT TIME ZONE"
            )
            cursor.execute(f"UPDATE {tbl} SET first_sent_at = sent_at WHERE first_sent_at IS NULL")
            self._db.connection.commit()
            logger.info(f"Migrated {tbl}: first_sent_at added and backfilled")
        except Exception as exc:
            logger.warning(f"Could not add first_sent_at to {tbl}: {exc}")
            try:
                self._db.connection.rollback()
            except Exception:
                pass
        finally:
            cursor.close()

    def ensure_profile_tables(self, profile_name: str) -> None:
        """Create per-profile emails_sent_<profile> and contact_forms_sent_<profile> tables."""
        safe = suffix(profile_name)
        emails_tbl = f"emails_sent_{safe}"
        forms_tbl = f"contact_forms_sent_{safe}"
        statements = profile_table_ddl(profile_name)

        cursor = self._db.connection.cursor()
        try:
            for stmt in statements:
                cursor.execute(stmt)
            self._db.connection.commit()
            self._ensure_first_sent_at(emails_tbl)
            logger.debug(f"Ensured profile tables for '{profile_name}': {emails_tbl}, {forms_tbl}")
        except Exception as e:
            logger.error(f"Failed to ensure profile tables for '{profile_name}': {e}")
            try:
                self._db.connection.rollback()
            except Exception:
                pass
        finally:
            cursor.close()

    def drop_orphan_default_tables(self) -> None:
        """Drop emails_sent_default / contact_forms_sent_default if they exist.

        These tables were created on the very first run before profiles existed.
        After profiles are set up with UUID-based tables they become orphans and
        should be removed so they don't confuse the UNION queries.
        """
        conn = self._db.conn
        if conn is None:
            return
        for tbl in ('emails_sent_default', 'contact_forms_sent_default'):
            try:
                cur = conn.cursor()
                cur.execute(
                    "SELECT 1 FROM information_schema.tables "
                    "WHERE table_schema = 'public' AND table_name = %s",
                    (tbl,),
                )
                if cur.fetchone():
                    cur.execute(f"DROP TABLE {tbl}")
                    conn.commit()
                    logger.info(f"  🗑️  Dropped orphan table: {tbl}")
                cur.close()
            except Exception as exc:
                logger.warning(f"  ⚠️ Could not drop orphan table {tbl}: {exc}")
                try:
                    conn.rollback()
                except Exception:
                    pass
