"""``sent_log``: the unified fast index over the per-profile sent tables.

The per-profile tables (``emails_sent_<sfx>``, ``contact_forms_sent_<sfx>``)
remain the source of truth; ``sent_log`` mirrors every insert, update and
delete, so the hot read paths (``load_sent_history*``) are one indexed
``GROUP BY`` instead of a ``UNION ALL`` over two tables per profile. Every
write path that changes a per-profile table mirrors the change here.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Optional

from database.profile_tables import suffix

if TYPE_CHECKING:
    from database.connection import Database

logger = logging.getLogger(__name__)


class SentLogRepository:
    """Backfill, availability probe and the mirror helpers of ``sent_log``.

    Reached as ``db.sent_log``. The other repositories call the ``mirror_*``
    helpers on their own cursor, inside their own transaction.

    Attributes:
        BASE_KEY: ``profile_key`` of rows from the base (non-suffixed) tables.
    """

    #: profile_key used for rows originating from the base (non-suffixed) tables.
    BASE_KEY = '__base__'

    def __init__(self, db: Database) -> None:
        """Bind to a database.

        Args:
            db: The connection owner; ``db.connection`` is read on every call.
        """
        self._db = db
        # None = unknown (lazy check), True/False after ensure_sent_log() or
        # the first available() probe on this connection.
        self._ok: Optional[bool] = None

    @classmethod
    def profile_key(cls, profile: Optional[str]) -> str:
        """Return the sent_log profile key for a profile identifier.

        Uses the per-profile table suffix (``database.profile_tables.suffix``)
        so one canonical key is shared between table naming and sent_log rows.
        ``None``/empty maps to the base-table marker (writes without a profile
        go to the base ``emails_sent`` / ``contact_forms_sent`` tables).

        Args:
            profile: Profile UUID, or None.

        Returns:
            The key stored in ``sent_log.profile_key``.
        """
        if not profile:
            return cls.BASE_KEY
        return suffix(profile)

    def ensure_sent_log(self) -> None:
        """Backfill sent_log from all sent tables (the startup heal).

        The table is created by the Alembic baseline revision. Idempotent:
        rows are upserted on ``(profile_key, channel, src_id)`` and only
        rewritten when ``sent_at``/``status`` actually changed, so repeated
        startups are cheap and writes made by older app versions (which do
        not mirror into sent_log) are healed on the next launch.

        Failure is non-fatal — the availability flag stays False and all
        readers fall back to the legacy UNION path.
        """
        if self._db.conn is None:
            return
        try:
            cur = self._db.connection.cursor()
            for base, channel in (('emails_sent', 'email'),
                                  ('contact_forms_sent', 'form')):
                sources: list[tuple[str, str]] = []
                # Base table (legacy pre-profile rows).
                cur.execute(
                    "SELECT 1 FROM pg_catalog.pg_tables "
                    "WHERE schemaname = 'public' AND tablename = %s",
                    (base,),
                )
                if cur.fetchone():
                    sources.append((base, self.BASE_KEY))
                for tbl in self._db.profile_tables.get_all_profile_table_names(base):
                    sources.append((tbl, tbl[len(base) + 1:]))
                for tbl, key in sources:
                    cur.execute(
                        f"""
                        INSERT INTO sent_log
                            (profile_key, channel, src_id, company_id, sent_at, status)
                        SELECT %s, %s, id, company_id, sent_at, status FROM {tbl}
                        WHERE company_id IS NOT NULL AND sent_at IS NOT NULL
                        ON CONFLICT (profile_key, channel, src_id) DO UPDATE
                        SET sent_at = EXCLUDED.sent_at, status = EXCLUDED.status
                        WHERE sent_log.sent_at IS DISTINCT FROM EXCLUDED.sent_at
                           OR sent_log.status IS DISTINCT FROM EXCLUDED.status
                        """,
                        (key, channel),
                    )
            self._db.connection.commit()
            cur.close()
            self._ok = True
            logger.info("✅ sent_log backfilled")
        except Exception as exc:
            logger.error(f"ensure_sent_log failed (readers fall back to UNION): {exc}")
            self._ok = False
            try:
                self._db.connection.rollback()
            except Exception:
                pass

    def available(self) -> bool:
        """Return True if sent_log exists (lazy probe, cached per connection)."""
        if self._ok is not None:
            return self._ok
        if self._db.conn is None:
            return False
        try:
            cur = self._db.connection.cursor()
            cur.execute(
                "SELECT 1 FROM pg_catalog.pg_tables "
                "WHERE schemaname = 'public' AND tablename = 'sent_log'"
            )
            self._ok = cur.fetchone() is not None
            cur.close()
        except Exception:
            try:
                self._db.connection.rollback()
            except Exception:
                pass
            self._ok = False
        return self._ok

    def mirror_upsert(
        self,
        cursor,
        profile: Optional[str],
        channel: str,
        src_id: Optional[int],
        company_id: Optional[int],
        status: Optional[str],
    ) -> None:
        """Savepoint-guarded upsert of one sent event into sent_log.

        Runs on the caller's cursor inside the caller's transaction. NEVER
        raises: the primary write (the email/form already left the wire) must
        survive a sent_log failure — the startup backfill heals gaps later.
        ``sent_at`` uses NOW(), which inside one transaction equals the NOW()
        the primary INSERT/UPDATE used.
        """
        if src_id is None or company_id is None or not self.available():
            return
        try:
            cursor.execute("SAVEPOINT sent_log_mirror")
            cursor.execute(
                """
                INSERT INTO sent_log
                    (profile_key, channel, src_id, company_id, sent_at, status)
                VALUES (%s, %s, %s, %s, NOW(), %s)
                ON CONFLICT (profile_key, channel, src_id) DO UPDATE
                SET sent_at = EXCLUDED.sent_at, status = EXCLUDED.status
                """,
                (self.profile_key(profile), channel, src_id, company_id, status),
            )
            cursor.execute("RELEASE SAVEPOINT sent_log_mirror")
        except Exception as exc:
            logger.warning(f"sent_log mirror upsert failed: {exc}")
            try:
                cursor.execute("ROLLBACK TO SAVEPOINT sent_log_mirror")
            except Exception:
                pass

    def mirror_delete(
        self,
        cursor,
        profile: Optional[str],
        channel: Optional[str] = None,
        src_ids: Optional[list] = None,
        company_ids: Optional[list] = None,
    ) -> None:
        """Savepoint-guarded delete of mirrored events (never raises).

        Scope narrows with each provided argument: whole profile(+channel),
        specific source rows, or specific companies.
        """
        if not self.available():
            return
        conds = ["profile_key = %s"]
        params: list = [self.profile_key(profile)]
        if channel is not None:
            conds.append("channel = %s")
            params.append(channel)
        if src_ids is not None:
            if not src_ids:
                return
            conds.append("src_id = ANY(%s)")
            params.append(list(src_ids))
        if company_ids is not None:
            if not company_ids:
                return
            conds.append("company_id = ANY(%s)")
            params.append(list(company_ids))
        try:
            cursor.execute("SAVEPOINT sent_log_mirror")
            cursor.execute(
                f"DELETE FROM sent_log WHERE {' AND '.join(conds)}", params
            )
            cursor.execute("RELEASE SAVEPOINT sent_log_mirror")
        except Exception as exc:
            logger.warning(f"sent_log mirror delete failed: {exc}")
            try:
                cursor.execute("ROLLBACK TO SAVEPOINT sent_log_mirror")
            except Exception:
                pass

    def mirror_status(
        self,
        cursor,
        profile: Optional[str],
        channel: str,
        status: str,
        src_id: Optional[int] = None,
        company_id: Optional[int] = None,
        old_statuses: Optional[tuple] = None,
    ) -> None:
        """Savepoint-guarded status update of mirrored events (never raises).

        Status is not used by sent-history reads, but the cross-profile
        dashboard queries (``db.stats``) count by it.
        """
        if not self.available():
            return
        conds = ["profile_key = %s", "channel = %s"]
        params: list = [self.profile_key(profile), channel]
        if src_id is not None:
            conds.append("src_id = %s")
            params.append(src_id)
        if company_id is not None:
            conds.append("company_id = %s")
            params.append(company_id)
        if old_statuses:
            conds.append("status = ANY(%s)")
            params.append(list(old_statuses))
        try:
            cursor.execute("SAVEPOINT sent_log_mirror")
            cursor.execute(
                f"UPDATE sent_log SET status = %s WHERE {' AND '.join(conds)}",
                [status] + params,
            )
            cursor.execute("RELEASE SAVEPOINT sent_log_mirror")
        except Exception as exc:
            logger.warning(f"sent_log mirror status update failed: {exc}")
            try:
                cursor.execute("ROLLBACK TO SAVEPOINT sent_log_mirror")
            except Exception:
                pass
