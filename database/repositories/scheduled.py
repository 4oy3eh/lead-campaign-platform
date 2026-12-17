"""Scheduled campaigns and the companies frozen under them.

``scheduled_campaigns`` holds one row per planned send day;
``scheduled_campaign_companies`` reserves the companies of each, so no other
campaign picks them meanwhile. Undoing a test campaign and blocking a company
also touch the per-profile ``emails_sent`` / ``contact_forms_sent`` tables
and mirror that into ``sent_log``.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from database.profile_tables import table_name
from database.sql_filters import is_test_address
from shared.delivery_outcome import MAY_HAVE_ARRIVED

if TYPE_CHECKING:
    from database.connection import Database

logger = logging.getLogger(__name__)


def _already_mailed_sql(table: str) -> str:
    """The query of :meth:`ScheduledRepository.get_reserved_already_mailed`.

    Args:
        table: The profile's ``emails_sent`` table.

    Returns:
        SQL taking the campaign id twice and the may-have-arrived mark.
    """
    return f"""
    WITH RECURSIVE chain AS (
        SELECT id, parent_id, created_at FROM scheduled_campaigns WHERE id = %s
        UNION
        SELECT p.id, p.parent_id, p.created_at
        FROM scheduled_campaigns p JOIN chain ON p.id = chain.parent_id
    )
    SELECT DISTINCT ON (scc.company_id)
           scc.company_id, es.status, es.error_message
    FROM scheduled_campaign_companies scc
    JOIN companies c ON c.id = scc.company_id
    JOIN {table} es ON es.company_id = scc.company_id
    WHERE scc.scheduled_campaign_id = %s AND scc.status = 'reserved'
      AND COALESCE(es.first_sent_at, es.sent_at)
          >= (SELECT MIN(created_at) FROM chain)
      AND (es.status IS DISTINCT FROM 'failed'
           OR POSITION(%s IN es.error_message) = 1)
      AND (LOWER(es.recipient_email) = LOWER(c.email)
           OR NOT {is_test_address("es.recipient_email")})
    ORDER BY scc.company_id, es.status = 'failed', es.id DESC
    """


class ScheduledRepository:
    """Scheduled campaigns and their reserved companies (``db.scheduled``)."""

    def __init__(self, db: Database) -> None:
        """Bind to a database.

        Args:
            db: The connection owner; ``db.connection`` is read on every call.
        """
        self._db = db

    def create_scheduled_campaign(
        self,
        profile_id: str,
        profile_name: str,
        name: str,
        scheduled_date: str,
        time_start: str,
        time_end: str,
        send_contact_forms: bool = False,
        filter_params_json: str = "{}",
        campaign_settings_json: str = "{}",
        is_test: bool = False,
    ) -> int:
        """Insert a new scheduled campaign and return its ID."""
        cursor = self._db.connection.cursor()
        try:
            cursor.execute(
                """
                INSERT INTO scheduled_campaigns
                    (profile_id, profile_name, name, scheduled_date, time_start, time_end,
                     send_contact_forms, filter_params, campaign_settings, is_test)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                RETURNING id
                """,
                (
                    profile_id, profile_name, name, scheduled_date,
                    time_start, time_end,
                    1 if send_contact_forms else 0,
                    filter_params_json, campaign_settings_json,
                    1 if is_test else 0,
                ),
            )
            row = cursor.fetchone()
            self._db.connection.commit()
            return row[0]
        except Exception as exc:
            self._db.connection.rollback()
            raise exc
        finally:
            cursor.close()

    def get_scheduled_campaigns(
        self, status_filter: list[str] | None = None
    ) -> list[dict]:
        """Return all scheduled campaigns ordered by date asc."""
        cursor = self._db.connection.cursor()
        try:
            if status_filter:
                placeholders = ",".join(["%s"] * len(status_filter))
                cursor.execute(
                    f"SELECT * FROM scheduled_campaigns "
                    f"WHERE status IN ({placeholders}) "
                    f"ORDER BY scheduled_date ASC, time_start ASC",
                    status_filter,
                )
            else:
                cursor.execute(
                    "SELECT * FROM scheduled_campaigns "
                    "ORDER BY scheduled_date ASC, time_start ASC"
                )
            cols = [d[0] for d in cursor.description]
            return [dict(zip(cols, row)) for row in cursor.fetchall()]
        finally:
            cursor.close()

    def get_scheduled_campaign(self, campaign_id: int) -> dict | None:
        """Return a single scheduled campaign or None."""
        cursor = self._db.connection.cursor()
        try:
            cursor.execute(
                "SELECT * FROM scheduled_campaigns WHERE id = %s", (campaign_id,)
            )
            row = cursor.fetchone()
            if row is None:
                return None
            cols = [d[0] for d in cursor.description]
            return dict(zip(cols, row))
        finally:
            cursor.close()

    def update_scheduled_campaign(self, campaign_id: int, **kwargs) -> None:
        """Update allowed fields on a scheduled campaign."""
        _allowed = {
            'name', 'scheduled_date', 'time_start', 'time_end', 'status',
            'send_contact_forms', 'filter_params', 'campaign_settings',
            'company_count', 'sent_count', 'failed_count',
            'started_at', 'completed_at', 'notes', 'parent_id',
        }
        sets = {k: v for k, v in kwargs.items() if k in _allowed}
        if not sets:
            return
        cols = ", ".join(f"{k} = %s" for k in sets)
        vals = list(sets.values()) + [campaign_id]
        cursor = self._db.connection.cursor()
        try:
            cursor.execute(
                f"UPDATE scheduled_campaigns SET {cols} WHERE id = %s", vals
            )
            self._db.connection.commit()
        except Exception as exc:
            self._db.connection.rollback()
            raise exc
        finally:
            cursor.close()

    def delete_scheduled_campaign(self, campaign_id: int) -> None:
        """Delete a scheduled campaign (CASCADE removes its companies)."""
        cursor = self._db.connection.cursor()
        try:
            cursor.execute(
                "DELETE FROM scheduled_campaigns WHERE id = %s", (campaign_id,)
            )
            self._db.connection.commit()
        except Exception as exc:
            self._db.connection.rollback()
            raise exc
        finally:
            cursor.close()

    def add_companies_to_scheduled_campaign(
        self, campaign_id: int, company_ids: list[int]
    ) -> None:
        """Freeze companies under a scheduled campaign."""
        if not company_ids:
            return
        cursor = self._db.connection.cursor()
        try:
            from psycopg2.extras import execute_values
            execute_values(
                cursor,
                "INSERT INTO scheduled_campaign_companies "
                "(scheduled_campaign_id, company_id) VALUES %s "
                "ON CONFLICT DO NOTHING",
                [(campaign_id, cid) for cid in company_ids],
            )
            cursor.execute(
                "UPDATE scheduled_campaigns SET company_count = "
                "(SELECT COUNT(*) FROM scheduled_campaign_companies "
                " WHERE scheduled_campaign_id = %s) WHERE id = %s",
                (campaign_id, campaign_id),
            )
            self._db.connection.commit()
        except Exception as exc:
            self._db.connection.rollback()
            raise exc
        finally:
            cursor.close()

    def replace_reserved_companies(
        self, campaign_id: int, company_ids: list[int]
    ) -> None:
        """Replace all reserved companies for a campaign (used on edit)."""
        cursor = self._db.connection.cursor()
        try:
            cursor.execute(
                "DELETE FROM scheduled_campaign_companies "
                "WHERE scheduled_campaign_id = %s AND status = 'reserved'",
                (campaign_id,),
            )
            if company_ids:
                from psycopg2.extras import execute_values
                execute_values(
                    cursor,
                    "INSERT INTO scheduled_campaign_companies "
                    "(scheduled_campaign_id, company_id) VALUES %s "
                    "ON CONFLICT DO NOTHING",
                    [(campaign_id, cid) for cid in company_ids],
                )
            self._update_campaign_counts_pg(cursor, campaign_id)
            self._db.connection.commit()
        except Exception as exc:
            self._db.connection.rollback()
            raise exc
        finally:
            cursor.close()

    def get_scheduled_campaign_companies(
        self, campaign_id: int, status: str | None = None
    ) -> list[dict]:
        """Return companies for a scheduled campaign, joined with company info."""
        cursor = self._db.connection.cursor()
        try:
            if status:
                cursor.execute(
                    """
                    SELECT scc.id as scc_id, scc.scheduled_campaign_id, scc.company_id,
                           scc.status, scc.error_message, scc.sent_at,
                           c.name AS company_name, c.city, c.industry, c.industry_ai_category,
                           c.industry_ai_subcategory, c.email, c.website
                    FROM scheduled_campaign_companies scc
                    JOIN companies c ON c.id = scc.company_id
                    WHERE scc.scheduled_campaign_id = %s AND scc.status = %s
                    ORDER BY c.name
                    """,
                    (campaign_id, status),
                )
            else:
                cursor.execute(
                    """
                    SELECT scc.id as scc_id, scc.scheduled_campaign_id, scc.company_id,
                           scc.status, scc.error_message, scc.sent_at,
                           c.name AS company_name, c.city, c.industry, c.industry_ai_category,
                           c.industry_ai_subcategory, c.email, c.website
                    FROM scheduled_campaign_companies scc
                    JOIN companies c ON c.id = scc.company_id
                    WHERE scc.scheduled_campaign_id = %s
                    ORDER BY scc.status, c.name
                    """,
                    (campaign_id,),
                )
            cols = [d[0] for d in cursor.description]
            return [dict(zip(cols, row)) for row in cursor.fetchall()]
        finally:
            cursor.close()

    def get_scheduled_campaign_companies_detail(
        self, campaign_id: int
    ) -> list[dict]:
        """Return full company details for all reserved companies in a campaign."""
        cursor = self._db.connection.cursor()
        try:
            cursor.execute(
                """
                SELECT c.name, c.address, c.plz, c.city, c.country,
                       c.email, c.phone, c.website, c.ceo_name,
                       c.industry, c.industry_ai_category, c.industry_ai_subcategory,
                       c.source
                FROM scheduled_campaign_companies scc
                JOIN companies c ON c.id = scc.company_id
                WHERE scc.scheduled_campaign_id = %s
                ORDER BY c.name
                """,
                (campaign_id,),
            )
            cols = [d[0] for d in cursor.description]
            return [dict(zip(cols, row)) for row in cursor.fetchall()]
        finally:
            cursor.close()

    def get_reserved_already_mailed(self, campaign_id: int) -> list[dict]:
        """Reserved firms of a campaign that its profile mailed since it was planned.

        A run that was stopped or crashed can leave a mailed firm reserved,
        when its status write failed, and Reschedule hands reserved firms on.
        "Planned" is the creation of the first campaign of the Reschedule chain.
        A mail that may have arrived counts; a refused one does not, nor does
        one to a test address of a test campaign.

        Args:
            campaign_id: The campaign about to start.

        Returns:
            ``company_id``, ``status`` and ``error_message`` of each firm's
            newest such mail, a delivered one before a failed one.
        """
        campaign = self.get_scheduled_campaign(campaign_id)
        tbl = table_name("emails_sent", (campaign or {}).get("profile_id") or None)
        cursor = self._db.connection.cursor()
        try:
            cursor.execute("SELECT to_regclass(%s)", (tbl,))
            if campaign is None or cursor.fetchone()[0] is None:
                return []
            cursor.execute(
                _already_mailed_sql(tbl),
                (campaign_id, campaign_id, MAY_HAVE_ARRIVED),
            )
            cols = [d[0] for d in cursor.description]
            return [dict(zip(cols, row)) for row in cursor.fetchall()]
        finally:
            cursor.close()

    def update_scheduled_company_status(
        self,
        campaign_id: int,
        company_id: int,
        status: str,
        error_message: str | None = None,
        sent_at: str | None = None,
    ) -> None:
        """Update the per-company status within a scheduled campaign."""
        cursor = self._db.connection.cursor()
        try:
            cursor.execute(
                """
                UPDATE scheduled_campaign_companies
                SET status = %s, error_message = %s,
                    sent_at = COALESCE(%s::TIMESTAMPTZ, sent_at)
                WHERE scheduled_campaign_id = %s AND company_id = %s
                """,
                (status, error_message, sent_at, campaign_id, company_id),
            )
            self._update_campaign_counts_pg(cursor, campaign_id)
            self._db.connection.commit()
        except Exception as exc:
            self._db.connection.rollback()
            raise exc
        finally:
            cursor.close()

    def get_reserved_company_ids(self) -> set[int]:
        """Return IDs of all companies currently reserved by any scheduled campaign."""
        cursor = self._db.connection.cursor()
        try:
            cursor.execute(
                "SELECT DISTINCT company_id FROM scheduled_campaign_companies "
                "WHERE status = 'reserved'"
            )
            return {row[0] for row in cursor.fetchall()}
        finally:
            cursor.close()

    def release_scheduled_company(self, campaign_id: int, company_id: int) -> None:
        """Mark a company as released (unfrozen) in a scheduled campaign."""
        cursor = self._db.connection.cursor()
        try:
            cursor.execute(
                "UPDATE scheduled_campaign_companies SET status = 'released' "
                "WHERE scheduled_campaign_id = %s AND company_id = %s",
                (campaign_id, company_id),
            )
            self._update_campaign_counts_pg(cursor, campaign_id)
            self._db.connection.commit()
        except Exception as exc:
            self._db.connection.rollback()
            raise exc
        finally:
            cursor.close()

    def release_test_campaign(self, campaign_id: int) -> int:
        """Full undo of a test campaign's sends: delete per-profile emails_sent
        and contact_forms_sent rows for its companies, mark all rows released.

        Returns the number of emails_sent rows deleted.
        """
        cursor = self._db.connection.cursor()
        try:
            cursor.execute(
                "SELECT profile_id FROM scheduled_campaigns WHERE id = %s",
                (campaign_id,),
            )
            row = cursor.fetchone()
            if not row:
                return 0
            profile_id = row[0]

            cursor.execute(
                "SELECT company_id FROM scheduled_campaign_companies "
                "WHERE scheduled_campaign_id = %s",
                (campaign_id,),
            )
            company_ids = [r[0] for r in cursor.fetchall()]

            deleted = 0
            if company_ids:
                emails_tbl = table_name('emails_sent', profile_id)
                forms_tbl = table_name('contact_forms_sent', profile_id)
                for tbl in (emails_tbl, forms_tbl):
                    cursor.execute(
                        "SELECT 1 FROM information_schema.tables WHERE table_name=%s",
                        (tbl,),
                    )
                    if not cursor.fetchone():
                        continue
                    cursor.execute(
                        f"DELETE FROM {tbl} WHERE company_id = ANY(%s)",
                        (company_ids,),
                    )
                    if tbl == emails_tbl:
                        deleted = cursor.rowcount or 0
                    self._db.sent_log.mirror_delete(
                        cursor,
                        profile_id,
                        channel='email' if tbl == emails_tbl else 'form',
                        company_ids=company_ids,
                    )

            cursor.execute(
                "UPDATE scheduled_campaign_companies SET status = 'released' "
                "WHERE scheduled_campaign_id = %s",
                (campaign_id,),
            )
            self._update_campaign_counts_pg(cursor, campaign_id)
            self._db.connection.commit()
            return deleted
        except Exception as exc:
            self._db.connection.rollback()
            raise exc
        finally:
            cursor.close()

    def block_scheduled_company(
        self,
        campaign_id: int,
        company_id: int,
    ) -> None:
        """Block a company: mark as blocked_by_user and harden its emails_sent record.

        The profile_id is read from scheduled_campaigns so the correct UUID-based
        emails_sent table is always targeted, regardless of how the caller identifies
        the profile.
        """
        cursor = self._db.connection.cursor()
        try:
            cursor.execute(
                "UPDATE scheduled_campaign_companies SET status = 'blocked_by_user' "
                "WHERE scheduled_campaign_id = %s AND company_id = %s",
                (campaign_id, company_id),
            )
            # Resolve profile_id from the campaign record — tables are UUID-named.
            cursor.execute(
                "SELECT profile_id FROM scheduled_campaigns WHERE id = %s",
                (campaign_id,),
            )
            row = cursor.fetchone()
            if row and row[0]:
                tbl = table_name('emails_sent', row[0])
                cursor.execute(
                    "SELECT 1 FROM pg_catalog.pg_tables "
                    "WHERE schemaname = 'public' AND tablename = %s",
                    (tbl,),
                )
                if cursor.fetchone():
                    cursor.execute(
                        f"UPDATE {tbl} SET status = 'blocked' "
                        f"WHERE company_id = %s AND status IN ('failed', 'sent')",
                        (company_id,),
                    )
                    hardened = cursor.rowcount or 0
                    self._db.sent_log.mirror_status(
                        cursor, row[0], 'email', 'blocked',
                        company_id=company_id,
                        old_statuses=('failed', 'sent'),
                    )
                    # A reserved/released firm was never mailed, so it has no
                    # row to harden — and 'blocked_by_user' above is read by
                    # nothing else, so the next Load offered it again. A
                    # 'blocked' row is what the sent history excludes.
                    if not hardened:
                        cursor.execute(
                            f"SELECT 1 FROM {tbl} WHERE company_id = %s LIMIT 1",
                            (company_id,),
                        )
                        if cursor.fetchone() is None:
                            cursor.execute(
                                f"INSERT INTO {tbl} (company_id, recipient_email, "
                                f"recipient_name, sent_at, status, error_message, exported) "
                                f"SELECT id, email, name, NOW(), 'blocked', "
                                f"'blocked_by_user', false FROM companies WHERE id = %s "
                                f"RETURNING id",
                                (company_id,),
                            )
                            inserted = cursor.fetchone()
                            if inserted:
                                self._db.sent_log.mirror_upsert(
                                    cursor, row[0], 'email', inserted[0],
                                    company_id, 'blocked',
                                )
            self._update_campaign_counts_pg(cursor, campaign_id)
            self._db.connection.commit()
        except Exception as exc:
            self._db.connection.rollback()
            raise exc
        finally:
            cursor.close()

    def _update_campaign_counts_pg(self, cursor, campaign_id: int) -> None:
        """Recompute and persist company/sent/failed counts (uses existing cursor)."""
        cursor.execute(
            """
            UPDATE scheduled_campaigns SET
                company_count = (
                    SELECT COUNT(*) FROM scheduled_campaign_companies
                    WHERE scheduled_campaign_id = %s),
                sent_count = (
                    SELECT COUNT(*) FROM scheduled_campaign_companies
                    WHERE scheduled_campaign_id = %s AND status = 'sent'),
                failed_count = (
                    SELECT COUNT(*) FROM scheduled_campaign_companies
                    WHERE scheduled_campaign_id = %s AND status = 'failed')
            WHERE id = %s
            """,
            (campaign_id, campaign_id, campaign_id, campaign_id),
        )
