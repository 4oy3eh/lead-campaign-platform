"""Statistics: the dashboard numbers, the per-profile overview counts, app_stats.

The cross-profile aggregates read ``sent_log`` (one indexed scan); the
per-profile dashboard and its fallback without ``sent_log`` read the
per-profile sent tables. ``app_stats`` holds small daily counters such as
the seconds the sender waited for Gemini.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Dict, Optional

from database.profile_tables import table_name

if TYPE_CHECKING:
    from database.connection import Database

logger = logging.getLogger(__name__)

#: Email statuses that count as delivered (``replied`` is legacy, still read).
SENT_OK_STATUSES = "('sent_1', 'sent_2', 'replied', 'in_process')"


class StatsRepository:
    """Dashboard and overview statistics (``db.stats``).

    The methods below the moved ones hold the SQL that used to live in
    ``controllers/stats_controller.py``; they raise on a database error
    (after the rollback in ``Database.read``) and leave the fallback value
    to the caller.
    """

    def __init__(self, db: Database) -> None:
        """Bind to a database.

        Args:
            db: The connection owner; ``db.connection`` is read on every call.
        """
        self._db = db

    def increment_stat_today(self, key: str, amount: int = 1) -> None:
        """Atomically add *amount* to a daily stat counter."""
        from datetime import datetime
        today = datetime.now().strftime('%Y-%m-%d')
        cursor = self._db.connection.cursor()
        try:
            cursor.execute(
                """
                INSERT INTO app_stats (stat_date, key, value) VALUES (%s, %s, %s)
                ON CONFLICT (stat_date, key)
                DO UPDATE SET value = app_stats.value + EXCLUDED.value
                """,
                (today, key, amount),
            )
            self._db.connection.commit()
        except Exception as exc:
            self._db.connection.rollback()
            logger.warning(f"increment_stat_today failed: {exc}")
        finally:
            cursor.close()

    def get_stat_today(self, key: str) -> int:
        """Return today's accumulated value for *key* (0 if never set)."""
        from datetime import datetime
        today = datetime.now().strftime('%Y-%m-%d')
        cursor = self._db.connection.cursor()
        try:
            cursor.execute(
                "SELECT value FROM app_stats WHERE stat_date = %s AND key = %s",
                (today, key),
            )
            row = cursor.fetchone()
            return row[0] if row else 0
        finally:
            cursor.close()

    def get_sent_counts_by_profile(self) -> Dict[str, int]:
        """Return ``{profile_key: emails_sent}`` for every profile in one scan.

        Read-only aggregate for the Profile Manager overview. One indexed
        ``GROUP BY`` over ``sent_log`` replaces a per-profile statistics call
        (which would be one query per row, ~80 on a large install).

        Keys are ``sent_log`` profile keys — map a profile with
        ``SentLogRepository.profile_key`` on its UUID before looking a row up.

        Returns:
            Mapping of profile key to sent-email count. Empty when sent_log is
            unavailable, so callers degrade to showing nothing rather than
            failing.
        """
        if self._db.conn is None or not self._db.sent_log.available():
            return {}
        try:
            cur = self._db.connection.cursor()
            cur.execute(
                "SELECT profile_key, COUNT(*) FROM sent_log "
                "WHERE channel = 'email' AND profile_key <> %s "
                "GROUP BY profile_key",
                (self._db.sent_log.BASE_KEY,),
            )
            return {row[0]: int(row[1]) for row in cur.fetchall()}
        except Exception as exc:
            logger.warning(f"get_sent_counts_by_profile failed: {exc}")
            try:
                self._db.connection.rollback()
            except Exception:
                pass
            return {}

    def get_reply_counts_by_profile(self) -> Dict[str, tuple]:
        """Return ``{profile_key: (waiting, answered)}`` in one scan.

        For the Profile Manager overview, which used to show a tick meaning
        "this firm has a reply mailbox". After the mailbox resolution was
        unified that tick became identical to the SMTP column beside it - every
        profile with SMTP credentials has a mailbox - so it said nothing. These
        numbers do: where answers are piling up, and where nothing has come back.

        One indexed ``GROUP BY`` over ``sent_log``, the same shape as
        :meth:`get_sent_counts_by_profile`; ``update_email_status`` mirrors
        every status change into that table, so the numbers stay live.

        ``replied`` is counted as answered alongside ``in_process``: it is a
        legacy status nothing writes any more, but old rows still carry it.

        Returns:
            Mapping of sent_log profile key to ``(waiting, answered)``. Empty
            when sent_log is unavailable, so callers degrade to showing nothing
            rather than failing.
        """
        if self._db.conn is None or not self._db.sent_log.available():
            return {}
        try:
            cur = self._db.connection.cursor()
            cur.execute(
                "SELECT profile_key, "
                "COUNT(*) FILTER (WHERE status IN ('sent_1', 'sent_2')), "
                "COUNT(*) FILTER (WHERE status IN ('in_process', 'replied')) "
                "FROM sent_log WHERE channel = 'email' AND profile_key <> %s "
                "GROUP BY profile_key",
                (self._db.sent_log.BASE_KEY,),
            )
            return {row[0]: (int(row[1]), int(row[2])) for row in cur.fetchall()}
        except Exception as exc:
            logger.warning(f"get_reply_counts_by_profile failed: {exc}")
            try:
                self._db.connection.rollback()
            except Exception:
                pass
            return {}

    def get_scheduled_counts_by_profile(self) -> Dict[str, int]:
        """Return ``{profile_id: companies still queued}`` in one scan.

        Counts companies reserved by scheduled campaigns that have not run yet,
        i.e. what is waiting to be sent per profile. Read-only.

        Returns:
            Mapping of profile UUID to queued company count; empty on error.
        """
        if self._db.conn is None:
            return {}
        try:
            cur = self._db.connection.cursor()
            cur.execute(
                "SELECT sc.profile_id, COUNT(*) "
                "FROM scheduled_campaign_companies scc "
                "JOIN scheduled_campaigns sc ON sc.id = scc.scheduled_campaign_id "
                "WHERE sc.status IN ('pending', 'running') AND scc.status = 'reserved' "
                "GROUP BY sc.profile_id"
            )
            return {row[0]: int(row[1]) for row in cur.fetchall()}
        except Exception as exc:
            logger.warning(f"get_scheduled_counts_by_profile failed: {exc}")
            try:
                self._db.connection.rollback()
            except Exception:
                pass
            return {}

    def get_cross_profile_dashboard_stats(self) -> Optional[Dict]:
        """Return the 4 cross-profile dashboard aggregates from ONE sent_log scan.

        One scan instead of three ``UNION ALL`` queries over 2 tables × N
        profiles. Semantics match those UNIONs: per-profile tables only (base
        rows excluded), today = ``DATE(sent_at) = CURRENT_DATE``, same status
        sets. Only rows
        with company_id/sent_at present are counted (sent_log never contains
        broken NULL rows — the legacy UNION counted those too).

        Returns:
            Dict with sent_today, total_sent, forms_sent, success_rate —
            or None when sent_log is unavailable (caller falls back to the
            legacy UNION path).
        """
        if self._db.conn is None or not self._db.sent_log.available():
            return None
        try:
            cur = self._db.connection.cursor()
            cur.execute(
                """
                SELECT
                    COUNT(*) FILTER (
                        WHERE channel = 'email' AND DATE(sent_at) = CURRENT_DATE
                    ) AS emails_today,
                    COUNT(*) FILTER (
                        WHERE channel = 'email' AND DATE(sent_at) = CURRENT_DATE
                          AND status IN ('sent_1','sent_2','replied','in_process')
                    ) AS emails_today_ok,
                    COUNT(*) FILTER (
                        WHERE channel = 'email'
                          AND status IN ('sent_1','sent_2','replied','in_process')
                    ) AS total_sent,
                    COUNT(*) FILTER (
                        WHERE channel = 'form' AND status = 'sent'
                    ) AS forms_sent
                FROM sent_log
                WHERE profile_key <> %s
                """,
                (self._db.sent_log.BASE_KEY,),
            )
            row = cur.fetchone()
            cur.close()
            if row is None:
                return None
            emails_today, emails_today_ok, total_sent, forms_sent = row
            success_rate = (
                round(emails_today_ok / emails_today * 100, 1)
                if emails_today else 0.0
            )
            return {
                "sent_today": emails_today,
                "total_sent": total_sent,
                "forms_sent": forms_sent,
                "success_rate": success_rate,
            }
        except Exception as exc:
            logger.error(f"get_cross_profile_dashboard_stats failed: {exc}")
            try:
                self._db.connection.rollback()
            except Exception:
                pass
            return None

    # ------------------------------------------------------------------
    # Dashboard queries (StatsController reads them)
    # ------------------------------------------------------------------

    def _count(self, sql: str, params: tuple = ()) -> int:
        """Run a statement whose one row has a ``count`` column; return it.

        Args:
            sql: ``SELECT COUNT(...) AS count ...``.
            params: Bind parameters.

        Returns:
            The count; 0 when no row came back.
        """
        rows = self._db.read(sql, params, dict_rows=True)
        return int(rows[0]["count"]) if rows else 0

    def count_emails_sent_today(self, profile_id: Optional[str]) -> int:
        """Count the profile's email records stamped today, whatever their status.

        Args:
            profile_id: Profile UUID; None means the legacy base table.

        Returns:
            The count.

        Raises:
            psycopg2.Error: Missing table or failed query (rolled back).
        """
        tbl = table_name("emails_sent", profile_id)
        return self._count(
            f"SELECT COUNT(*) AS count FROM {tbl} WHERE DATE(sent_at) = CURRENT_DATE"
        )

    def get_email_outcomes_today(self, profile_id: Optional[str]) -> Dict[str, int]:
        """Return today's delivered and total email records of the profile.

        Args:
            profile_id: Profile UUID; None means the legacy base table.

        Returns:
            ``{"success": n, "total": n}``.

        Raises:
            psycopg2.Error: Missing table or failed query (rolled back).
        """
        tbl = table_name("emails_sent", profile_id)
        rows = self._db.read(
            f"SELECT COUNT(CASE WHEN status IN {SENT_OK_STATUSES} THEN 1 END) AS success, "
            f"COUNT(*) AS total FROM {tbl} WHERE DATE(sent_at) = CURRENT_DATE",
            dict_rows=True,
        )
        return rows[0]

    def count_active_conversations(self, profile_id: Optional[str]) -> int:
        """Count the companies whose email the profile marked as answered (``in_process``).

        Args:
            profile_id: Profile UUID; None means the legacy base table.

        Returns:
            Distinct companies.

        Raises:
            psycopg2.Error: Missing table or failed query (rolled back).
        """
        tbl = table_name("emails_sent", profile_id)
        return self._count(
            f"SELECT COUNT(DISTINCT company_id) AS count FROM {tbl} "
            "WHERE status = 'in_process'"
        )

    def count_emails_sent(self, profile_id: Optional[str]) -> int:
        """Count the profile's delivered emails of all time.

        Args:
            profile_id: Profile UUID; None means the legacy base table.

        Returns:
            The count.

        Raises:
            psycopg2.Error: Missing table or failed query (rolled back).
        """
        tbl = table_name("emails_sent", profile_id)
        return self._count(
            f"SELECT COUNT(*) AS count FROM {tbl} WHERE status IN {SENT_OK_STATUSES}"
        )

    def count_forms_sent(self, profile_id: Optional[str]) -> int:
        """Count the profile's sent contact forms of all time.

        Args:
            profile_id: Profile UUID; None means the legacy base table.

        Returns:
            The count.

        Raises:
            psycopg2.Error: Missing table or failed query (rolled back).
        """
        tbl = table_name("contact_forms_sent", profile_id)
        return self._count(f"SELECT COUNT(*) AS count FROM {tbl} WHERE status = 'sent'")

    def get_daily_email_counts(self, profile_id: Optional[str], days: int) -> list[dict]:
        """Return the profile's email records per day over the last *days* days.

        Args:
            profile_id: Profile UUID; None means the legacy base table.
            days: How far back from now.

        Returns:
            ``{"date": date, "count": n}`` rows, newest day first.

        Raises:
            psycopg2.Error: Missing table or failed query (rolled back).
        """
        tbl = table_name("emails_sent", profile_id)
        return self._db.read(
            f"SELECT DATE(sent_at) AS date, COUNT(*) AS count FROM {tbl} "
            "WHERE sent_at >= NOW() - make_interval(days => %s) "
            "GROUP BY DATE(sent_at) ORDER BY date DESC",
            (int(days),),
            dict_rows=True,
        )

    def get_email_outcomes(self, profile_id: Optional[str], days: int) -> Dict[str, int]:
        """Return delivered and failed email records over the last *days* days.

        Args:
            profile_id: Profile UUID; None means the legacy base table.
            days: How far back from now.

        Returns:
            ``{"success": n, "failed": n}``.

        Raises:
            psycopg2.Error: Missing table or failed query (rolled back).
        """
        tbl = table_name("emails_sent", profile_id)
        rows = self._db.read(
            f"SELECT COUNT(CASE WHEN status IN {SENT_OK_STATUSES} THEN 1 END) AS success, "
            "COUNT(CASE WHEN status = 'failed' THEN 1 END) AS failed "
            f"FROM {tbl} WHERE sent_at >= NOW() - make_interval(days => %s)",
            (int(days),),
            dict_rows=True,
        )
        return rows[0]

    def get_failed_emails_today(self, profile_id: Optional[str]) -> list[dict]:
        """Return today's failed emails of the profile, newest first.

        Args:
            profile_id: Profile UUID; None means the legacy base table.

        Returns:
            Rows with ``sent_at``, ``recipient_email``, ``company_name``,
            ``city``, ``error_message``.

        Raises:
            psycopg2.Error: Missing table or failed query (rolled back).
        """
        tbl = table_name("emails_sent", profile_id)
        return self._db.read(
            "SELECT e.sent_at, e.recipient_email, c.name AS company_name, c.city, "
            f"e.error_message FROM {tbl} e LEFT JOIN companies c ON e.company_id = c.id "
            "WHERE DATE(e.sent_at) = CURRENT_DATE AND e.status = 'failed' "
            "ORDER BY e.sent_at DESC",
            dict_rows=True,
        )

    def get_failed_forms_today(self, profile_id: Optional[str]) -> list[dict]:
        """Return today's failed contact forms of the profile, newest first.

        Args:
            profile_id: Profile UUID; None means the legacy base table.

        Returns:
            Rows with ``sent_at``, ``company_name``, ``city``, ``website``,
            ``error_message``.

        Raises:
            psycopg2.Error: Missing table or failed query (rolled back).
        """
        tbl = table_name("contact_forms_sent", profile_id)
        return self._db.read(
            "SELECT cf.sent_at, c.name AS company_name, c.city, c.website, "
            f"cf.error_message FROM {tbl} cf LEFT JOIN companies c ON cf.company_id = c.id "
            "WHERE DATE(cf.sent_at) = CURRENT_DATE AND cf.status = 'failed' "
            "ORDER BY cf.sent_at DESC",
            dict_rows=True,
        )

    # ------------------------------------------------------------------
    # Cross-profile fallback without sent_log: UNION over every profile table
    # ------------------------------------------------------------------

    def _union_all(self, base: str, select: str, where: str) -> Optional[str]:
        """Build ``SELECT <select> FROM t WHERE <where>`` over every ``<base>_*`` table.

        Args:
            base: ``"emails_sent"`` or ``"contact_forms_sent"``.
            select: The select list of each part.
            where: The condition of each part.

        Returns:
            The ``UNION ALL`` of the parts, or None when no such table exists.
        """
        tables = self._db.profile_tables.get_all_profile_table_names(base)
        if not tables:
            return None
        return " UNION ALL ".join(f"SELECT {select} FROM {t} WHERE {where}" for t in tables)

    def count_emails_sent_today_all_profiles(self) -> int:
        """Count every profile's email records stamped today.

        Returns:
            The count; 0 without profile tables.

        Raises:
            psycopg2.Error: The query failed (rolled back).
        """
        union = self._union_all("emails_sent", "1", "DATE(sent_at) = CURRENT_DATE")
        return self._count(f"SELECT COUNT(*) AS count FROM ({union}) AS t") if union else 0

    def count_emails_sent_all_profiles(self) -> int:
        """Count every profile's delivered emails of all time.

        Returns:
            The count; 0 without profile tables.

        Raises:
            psycopg2.Error: The query failed (rolled back).
        """
        union = self._union_all("emails_sent", "1", f"status IN {SENT_OK_STATUSES}")
        return self._count(f"SELECT COUNT(*) AS count FROM ({union}) AS t") if union else 0

    def count_forms_sent_all_profiles(self) -> int:
        """Count every profile's sent contact forms of all time.

        Returns:
            The count; 0 without profile tables.

        Raises:
            psycopg2.Error: The query failed (rolled back).
        """
        union = self._union_all("contact_forms_sent", "1", "status = 'sent'")
        return self._count(f"SELECT COUNT(*) AS count FROM ({union}) AS t") if union else 0

    def get_email_outcomes_today_all_profiles(self) -> Dict[str, int]:
        """Return today's delivered and total email records across every profile.

        Returns:
            ``{"success": n, "total": n}``; zeros without profile tables.

        Raises:
            psycopg2.Error: The query failed (rolled back).
        """
        union = self._union_all("emails_sent", "status", "DATE(sent_at) = CURRENT_DATE")
        if union is None:
            return {"success": 0, "total": 0}
        rows = self._db.read(
            f"SELECT COUNT(CASE WHEN status IN {SENT_OK_STATUSES} THEN 1 END) AS success, "
            f"COUNT(*) AS total FROM ({union}) AS t",
            dict_rows=True,
        )
        return rows[0]
