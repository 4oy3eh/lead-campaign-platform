"""Follow-ups: which first emails are due one, and the scheduled follow-ups.

The candidates come from the per-profile ``emails_sent_<suffix>`` tables
(rows still at ``sent_1``); ``scheduled_followups`` holds the planned
follow-up runs the scheduler starts.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Dict, List, Optional

from psycopg2.extras import RealDictCursor

from database.profile_tables import table_name
from database.sql_filters import (
    FOLLOWUP_ORDER,
    latest_mail_condition,
    normalize_company_fields,
)

if TYPE_CHECKING:
    from database.connection import Database

logger = logging.getLogger(__name__)


class FollowupsRepository:
    """Follow-up candidates and scheduled follow-ups (``db.followups``)."""

    def __init__(self, db: Database) -> None:
        """Bind to a database.

        Args:
            db: The connection owner; ``db.connection`` is read on every call.
        """
        self._db = db

    def get_companies_for_followup(
        self,
        days_since_sent: int,
        profile_name: Optional[str] = None,
    ) -> List[Dict]:
        """
        Get companies ready for followup email.

        Criteria:
        - status = 'sent_1' (first email sent, not yet replied)
        - sent_at + days_since_sent <= NOW
        - Has smtp_message_id for threading
        - The firm's latest mail, so one row per firm
        """
        # Self-heal: ensure the per-profile emails_sent table has every
        # column referenced by the SELECT below (e.g. pdf_count added later).
        if profile_name:
            self._db.profile_tables.ensure_profile_tables(profile_name)
        tbl = table_name('emails_sent', profile_name)
        cursor = self._db.connection.cursor(cursor_factory=RealDictCursor)

        cursor.execute(f"""
            SELECT
                c.id            AS company_id,
                c.name          AS company_name,
                c.name          AS firma,
                c.address       AS strasse,
                c.plz,
                c.city,
                c.city          AS ort,
                es.recipient_email AS email,
                c.ceo_name,
                c.ceo_gender,
                es.id           AS email_sent_id,
                es.smtp_message_id,
                es.sent_at,
                es.letter_date_1,
                es.letter_date_2,
                es.ki_text,
                c.website,
                COALESCE(es.pdf_count, 2) AS pdf_count,
                EXTRACT(DAY FROM (NOW() - es.sent_at)) AS days_passed
            FROM companies c
            INNER JOIN {tbl} es ON c.id = es.company_id
            WHERE es.status = 'sent_1'
              AND es.smtp_message_id IS NOT NULL
              AND es.sent_at <= NOW() - INTERVAL '{days_since_sent} days'
              AND {latest_mail_condition(tbl)}
            ORDER BY {FOLLOWUP_ORDER}
        """)

        results = cursor.fetchall()
        cursor.close()

        companies = []
        for row in results:
            company = dict(row)
            normalize_company_fields(company)
            companies.append(company)

        logger.info(f"Found {len(companies)} companies ready for followup (>{days_since_sent} days)")
        return companies

    def get_companies_for_followup_by_ids(
        self,
        email_sent_ids: list[int],
        profile_name: str | None = None,
    ) -> list[dict]:
        """Return followup-ready rows for a specific list of emails_sent.id.

        Only returns rows still at status='sent_1' that are the firm's latest mail.
        Used by FollowupScheduledWorker for manual scheduled followups.
        """
        if not email_sent_ids:
            return []
        # Self-heal: same reason as get_companies_for_followup — the SELECT
        # below references pdf_count which was added by later migration.
        if profile_name:
            self._db.profile_tables.ensure_profile_tables(profile_name)
        tbl = table_name("emails_sent", profile_name)
        placeholders = ",".join(["%s"] * len(email_sent_ids))
        cursor = self._db.connection.cursor(cursor_factory=RealDictCursor)
        try:
            cursor.execute(
                f"""
                SELECT
                    c.id            AS company_id,
                    c.name          AS company_name,
                    c.name          AS firma,
                    c.address       AS strasse,
                    c.plz,
                    c.city,
                    c.city          AS ort,
                    es.recipient_email AS email,
                    c.ceo_name,
                    c.ceo_gender,
                    es.id           AS email_sent_id,
                    es.smtp_message_id,
                    es.sent_at,
                    es.letter_date_1,
                    es.letter_date_2,
                    es.ki_text,
                    c.website,
                    COALESCE(es.pdf_count, 2) AS pdf_count,
                    EXTRACT(DAY FROM (NOW() - es.sent_at)) AS days_passed
                FROM companies c
                INNER JOIN {tbl} es ON c.id = es.company_id
                WHERE es.id IN ({placeholders})
                  AND es.status = 'sent_1'
                  AND es.smtp_message_id IS NOT NULL
                  AND {latest_mail_condition(tbl)}
                ORDER BY {FOLLOWUP_ORDER}
                """,
                email_sent_ids,
            )
            companies = []
            for row in cursor.fetchall():
                company = dict(row)
                normalize_company_fields(company)
                companies.append(company)
            return companies
        finally:
            cursor.close()

    def create_scheduled_followup(
        self,
        campaign_id: int | None,
        profile_id: str,
        profile_name: str,
        scheduled_date: str,
        email_sent_ids: str | None = None,
        time_start: str | None = None,
        delay_seconds: int | None = None,
    ) -> int:
        """Insert a scheduled followup and return its ID.

        Args:
            campaign_id:    Parent campaign ID (None for manual followups).
            email_sent_ids: JSON array of emails_sent.id for manual followups.
            time_start:     Optional 'HH:MM' when to start sending.
            delay_seconds:  Optional delay between emails in seconds.
        """
        cursor = self._db.connection.cursor()
        try:
            cursor.execute(
                """
                INSERT INTO scheduled_followups
                    (campaign_id, profile_id, profile_name, scheduled_date,
                     email_sent_ids, time_start, delay_seconds)
                VALUES (%s, %s, %s, %s, %s, %s, %s)
                RETURNING id
                """,
                (
                    campaign_id, profile_id, profile_name, scheduled_date,
                    email_sent_ids, time_start, delay_seconds,
                ),
            )
            new_id = cursor.fetchone()[0]
            self._db.connection.commit()
            return new_id
        except Exception:
            self._db.connection.rollback()
            raise
        finally:
            cursor.close()

    def get_scheduled_followups(
        self, status_filter: list[str] | None = None
    ) -> list[dict]:
        """Return all scheduled followups ordered by scheduled_date asc."""
        cursor = self._db.connection.cursor()
        try:
            if status_filter:
                placeholders = ",".join(["%s"] * len(status_filter))
                cursor.execute(
                    f"SELECT * FROM scheduled_followups "
                    f"WHERE status IN ({placeholders}) "
                    f"ORDER BY scheduled_date ASC",
                    status_filter,
                )
            else:
                cursor.execute(
                    "SELECT * FROM scheduled_followups ORDER BY scheduled_date ASC"
                )
            cols = [d[0] for d in cursor.description]
            return [dict(zip(cols, row)) for row in cursor.fetchall()]
        finally:
            cursor.close()

    def get_scheduled_followup(self, followup_id: int) -> dict | None:
        """Return a single scheduled followup or None."""
        cursor = self._db.connection.cursor()
        try:
            cursor.execute(
                "SELECT * FROM scheduled_followups WHERE id = %s", (followup_id,)
            )
            row = cursor.fetchone()
            if not row:
                return None
            cols = [d[0] for d in cursor.description]
            return dict(zip(cols, row))
        finally:
            cursor.close()

    def update_scheduled_followup(self, followup_id: int, **kwargs) -> None:
        """Update allowed fields on a scheduled followup."""
        _allowed = {
            "scheduled_date", "time_start", "delay_seconds", "status", "imap_done",
            "sent_count", "failed_count", "started_at", "completed_at",
            "profile_name", "email_sent_ids", "last_error",
        }
        sets = {k: v for k, v in kwargs.items() if k in _allowed}
        if not sets:
            return
        cols = ", ".join(f"{k} = %s" for k in sets)
        vals = list(sets.values()) + [followup_id]
        cursor = self._db.connection.cursor()
        try:
            cursor.execute(
                f"UPDATE scheduled_followups SET {cols} WHERE id = %s", vals
            )
            self._db.connection.commit()
        except Exception:
            self._db.connection.rollback()
            raise
        finally:
            cursor.close()

    def delete_scheduled_followup(self, followup_id: int) -> None:
        """Delete a scheduled followup."""
        cursor = self._db.connection.cursor()
        try:
            cursor.execute(
                "DELETE FROM scheduled_followups WHERE id = %s", (followup_id,)
            )
            self._db.connection.commit()
        except Exception:
            self._db.connection.rollback()
            raise
        finally:
            cursor.close()

    def cancel_pending_scheduled_followups(self) -> list[int]:
        """Cancel every followup that is still waiting to be sent.

        One conditional UPDATE, so a followup the scheduler starts in the same
        instant is either cancelled before it starts or left 'running' - never
        a running worker whose row says 'cancelled'. Sent, missed, failed and
        already-cancelled rows are not touched.

        Returns:
            The ids that were cancelled.
        """
        cursor = self._db.connection.cursor()
        try:
            cursor.execute(
                "UPDATE scheduled_followups SET status = 'cancelled' "
                "WHERE status = 'pending' RETURNING id"
            )
            ids = sorted(row[0] for row in cursor.fetchall())
            self._db.connection.commit()
            return ids
        except Exception:
            self._db.connection.rollback()
            raise
        finally:
            cursor.close()

    def get_pending_followups_due(self) -> list[dict]:
        """Return pending followups whose scheduled_date + time_start <= now.

        "Now" is this PC's local clock — the one every other schedule check
        (campaign windows, the followup send cutoff) uses. The server's
        CURRENT_DATE/LOCALTIME follow the PostgreSQL timezone, often UTC,
        which shifted followups by hours and pushed late starts past the
        cutoff so they never fired.
        """
        from datetime import datetime
        now = datetime.now()
        cursor = self._db.connection.cursor()
        try:
            cursor.execute(
                "SELECT * FROM scheduled_followups "
                "WHERE status = 'pending' "
                "  AND scheduled_date::date <= %s::date "
                "  AND (time_start IS NULL OR "
                "       time_start::time <= %s::time) "
                "ORDER BY scheduled_date ASC",
                (now.date().isoformat(), now.strftime("%H:%M:%S")),
            )
            cols = [d[0] for d in cursor.description]
            return [dict(zip(cols, row)) for row in cursor.fetchall()]
        finally:
            cursor.close()
