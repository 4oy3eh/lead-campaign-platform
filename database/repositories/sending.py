"""Email sending records: the per-profile ``emails_sent_<suffix>`` tables.

Every write mirrors itself into ``sent_log`` through ``db.sent_log`` on the
same cursor, inside the same transaction.
"""

from __future__ import annotations

import logging
from datetime import date
from typing import TYPE_CHECKING, Dict, List, Optional

from psycopg2.extras import RealDictCursor

from database.profile_tables import table_name
from database.sql_filters import latest_mail_condition

if TYPE_CHECKING:
    from database.connection import Database

logger = logging.getLogger(__name__)

#: Failed AI-text days count only within this many days, today included:
#: a bad day older than that no longer brings a firm closer to "failed".
KI_TEXT_WINDOW_DAYS = 30


class SendingRepository:
    """Writes and reads of sent emails (``db.sending``).

    Covers the first email and the followup (``mark_email_sent``,
    ``mark_followup_sent``), status changes, the tracking and statistics
    reads, the pending rows the reply check matches against, and the release
    of every send to one recipient.
    """

    def __init__(self, db: Database) -> None:
        """Bind to a database.

        Args:
            db: The connection owner; ``db.connection`` is read on every call.
        """
        self._db = db

    def mark_email_sent(
        self,
        company_id: int,
        recipient_email: str,
        recipient_name: str,
        status: str,
        message_id: Optional[int] = None,
        smtp_message_id: Optional[str] = None,
        error_message: Optional[str] = None,
        letter_date_1: Optional[str] = None,
        letter_date_2: Optional[str] = None,
        ki_text: Optional[str] = None,
        pdf_count: int = 2,
        profile_name: Optional[str] = None,
        provider_message_id: Optional[str] = None,
    ) -> int:
        """
        Mark email as sent in database.

        Args:
            pdf_count: Number of PDF letters attached to this email (0/1/2);
                stored so the followup re-attaches exactly the same set.

        Returns:
            email_sent record id
        """
        tbl = table_name('emails_sent', profile_name)

        query = f"""
            INSERT INTO {tbl} (
                company_id,
                message_id,
                recipient_email,
                recipient_name,
                sent_at,
                status,
                smtp_message_id,
                error_message,
                letter_date_1,
                letter_date_2,
                exported,
                ki_text,
                pdf_count,
                provider_message_id,
                first_sent_at
            ) VALUES (
                %s, %s, %s, %s, NOW(), %s, %s, %s, %s, %s, false, %s, %s, %s, NOW()
            )
            RETURNING id
        """

        with self._db.write_lock:
            cursor = self._db.connection.cursor()
            try:
                # Overwrite any previous failed attempt so each company has at most
                # one failed row (most recent). Guarded by a savepoint: the table may
                # not exist yet, and in PostgreSQL a failed statement aborts the whole
                # transaction, which would take the INSERT below down with it.
                try:
                    cursor.execute("SAVEPOINT drop_previous_failure")
                    cursor.execute(
                        f"DELETE FROM {tbl} WHERE company_id = %s AND status = 'failed' "
                        f"RETURNING id",
                        (company_id,),
                    )
                    removed = [r[0] for r in cursor.fetchall()]
                    if removed:
                        self._db.sent_log.mirror_delete(
                            cursor, profile_name, channel='email', src_ids=removed
                        )
                    cursor.execute("RELEASE SAVEPOINT drop_previous_failure")
                except Exception as exc:
                    logger.debug(f"Could not drop the previous failed row: {exc}")
                    cursor.execute("ROLLBACK TO SAVEPOINT drop_previous_failure")

                cursor.execute(query, (
                    company_id,
                    message_id,
                    recipient_email,
                    recipient_name,
                    status,
                    smtp_message_id,
                    error_message,
                    letter_date_1,
                    letter_date_2,
                    ki_text,
                    pdf_count,
                    provider_message_id
                ))
                email_id = cursor.fetchone()[0]
                self._db.sent_log.mirror_upsert(
                    cursor, profile_name, 'email', email_id, company_id, status
                )
                self._db.connection.commit()
            except Exception as exc:
                logger.error(f"mark_email_sent failed for company {company_id}: {exc}")
                try:
                    self._db.connection.rollback()
                except Exception:
                    pass
                raise
            finally:
                cursor.close()

        return email_id

    def record_ki_text_failure(
        self, profile_id: str, company_id: int, day: date, reason: str
    ) -> int:
        """Record a day on which the firm got no AI letter text.

        The same day twice counts once: the row of that day is kept as it is.
        Only the days of the last :data:`KI_TEXT_WINDOW_DAYS` up to *day*
        count; older rows stay in the table and are ignored.

        Args:
            profile_id: The profile's UUID.
            company_id: The firm.
            day: The day of the failure (Europe/Berlin), passed in by the caller.
            reason: Why the text failed (the technical message), cut to 500 characters.

        Returns:
            On how many distinct days within the window the firm has now
            failed for this profile.

        Raises:
            psycopg2.Error: The write failed; nothing was recorded.
        """
        with self._db.write_lock:
            cursor = self._db.connection.cursor()
            try:
                cursor.execute(
                    "INSERT INTO ki_text_failures (profile_id, company_id, day, reason) "
                    "VALUES (%s, %s, %s, %s) ON CONFLICT DO NOTHING",
                    (profile_id, company_id, day, reason[:500]),
                )
                cursor.execute(
                    "SELECT COUNT(*) FROM ki_text_failures "
                    "WHERE profile_id = %s AND company_id = %s "
                    "AND day > %s - %s AND day <= %s",
                    (profile_id, company_id, day, KI_TEXT_WINDOW_DAYS, day),
                )
                days = cursor.fetchone()[0]
                self._db.connection.commit()
            except Exception:
                self._db.connection.rollback()
                raise
            finally:
                cursor.close()
        return days

    def clear_ki_text_failures(self, profile_id: str, company_id: int) -> None:
        """Forget the firm's failed AI-text days for this profile: a mail went out.

        Args:
            profile_id: The profile's UUID.
            company_id: The firm that was mailed.

        Raises:
            psycopg2.Error: The delete failed; the days stay.
        """
        with self._db.write_lock:
            cursor = self._db.connection.cursor()
            try:
                cursor.execute(
                    "DELETE FROM ki_text_failures WHERE profile_id = %s AND company_id = %s",
                    (profile_id, company_id),
                )
                self._db.connection.commit()
            except Exception:
                self._db.connection.rollback()
                raise
            finally:
                cursor.close()

    def count_failed_companies(
        self,
        company_ids: list[int],
        profile_name: Optional[str] = None,
    ) -> int:
        """Return how many of the given company IDs have a failed email send record.

        Args:
            company_ids: IDs to check (typically the currently loaded campaign list).
            profile_name: Profile override; uses active profile when None.

        Returns:
            Number of companies with at least one 'failed' row.
        """
        if not company_ids:
            return 0
        tbl = table_name('emails_sent', profile_name)
        try:
            placeholders = ','.join('%s' for _ in company_ids)
            cursor = self._db.connection.cursor()
            cursor.execute(
                f"SELECT COUNT(DISTINCT company_id) FROM {tbl} "
                f"WHERE company_id IN ({placeholders}) AND status = 'failed'",
                company_ids,
            )
            row = cursor.fetchone()
            cursor.close()
            return row[0] if row else 0
        except Exception:
            return 0

    def update_email_status(
        self,
        email_sent_id: int,
        status: str,
        error_message: Optional[str] = None,
        profile_name: Optional[str] = None,
    ):
        """Update email status in database"""
        tbl = table_name('emails_sent', profile_name)
        with self._db.write_lock:
            cursor = self._db.connection.cursor()
            try:
                cursor.execute(f"""
                    UPDATE {tbl}
                    SET status = %s,
                        error_message = %s
                    WHERE id = %s
                """, (status, error_message, email_sent_id))
                self._db.sent_log.mirror_status(
                    cursor, profile_name, 'email', status, src_id=email_sent_id
                )
                self._db.connection.commit()
            except Exception:
                self._db.connection.rollback()
                raise
            finally:
                cursor.close()
        logger.info(f"Updated email {email_sent_id} status to '{status}'")

    def mark_followup_sent(
        self,
        company_id: int,
        recipient_email: str,
        recipient_name: str,
        smtp_message_id: str,
        original_message_id: str,
        letter_date_1: str,
        letter_date_2: str,
        status: str = 'sent_2',
        profile_name: Optional[str] = None,
        email_sent_id: Optional[int] = None,
        error_message: Optional[str] = None,
    ) -> int:
        """
        Mark followup email as sent.

        Updates the sent_1 record the followup answered to sent_2 so the
        company is excluded from future followup queries. The original
        smtp_message_id is kept; the followup's ID goes into
        followup_message_id so a reply to either email is still matched.

        A record that is no longer at sent_1 (a reply was detected while the
        followup was on its way) keeps its status — only followup_message_id
        is stored. It is never duplicated: the old fallback INSERTed a fresh
        sent_2 row in that case, which left a replied company with a phantom
        second record. A new row is inserted only when the company has no
        record at all in this table (legacy callers without an id).

        Args:
            email_sent_id: The emails_sent row the followup answered. Callers
                should always pass it; without it the latest sent_1 row of
                the company is used, which is ambiguous when the company has
                more than one.
            error_message: Stored with the row, for a followup that may have
                arrived; the row moves on all the same.

        Returns:
            email_sent record id
        """
        tbl = table_name('emails_sent', profile_name)
        with self._db.write_lock:
            cursor = self._db.connection.cursor()
            try:
                if email_sent_id is not None:
                    target = email_sent_id
                else:
                    cursor.execute(f"""
                        SELECT id FROM {tbl}
                        WHERE company_id = %s AND status = 'sent_1'
                        ORDER BY sent_at DESC
                        LIMIT 1
                    """, (company_id,))
                    row = cursor.fetchone()
                    target = row[0] if row else None

                email_id = None
                if target is not None:
                    cursor.execute(f"""
                        UPDATE {tbl}
                        SET status              = %s,
                            followup_message_id = %s,
                            letter_date_1       = %s,
                            letter_date_2       = %s,
                            first_sent_at       = COALESCE(first_sent_at, sent_at),
                            sent_at             = NOW(),
                            error_message       = COALESCE(%s, error_message)
                        WHERE id = %s AND status = 'sent_1'
                        RETURNING id
                    """, (status, smtp_message_id, letter_date_1, letter_date_2,
                          error_message, target))
                    row = cursor.fetchone()
                    if row:
                        email_id = row[0]
                        # Same src_id → ON CONFLICT DO UPDATE refreshes sent_at + status.
                        self._db.sent_log.mirror_upsert(
                            cursor, profile_name, 'email', email_id, company_id, status
                        )
                    else:
                        # Status moved on meanwhile (reply detected, blocked):
                        # keep it, remember only the followup's Message-ID.
                        cursor.execute(
                            f"UPDATE {tbl} SET followup_message_id = %s "
                            f"WHERE id = %s RETURNING id",
                            (smtp_message_id, target),
                        )
                        row = cursor.fetchone()
                        if row:
                            email_id = row[0]
                            logger.warning(
                                f"Followup for company {company_id} delivered, but "
                                f"emails_sent #{target} is no longer at sent_1 — "
                                f"status left unchanged"
                            )

                if email_id is None:
                    cursor.execute(
                        f"SELECT id FROM {tbl} WHERE company_id = %s "
                        f"ORDER BY sent_at DESC LIMIT 1",
                        (company_id,),
                    )
                    existing = cursor.fetchone()
                    if existing:
                        email_id = existing[0]
                        logger.warning(
                            f"Followup for company {company_id}: no sent_1 record — "
                            f"not creating a second one (latest is #{email_id})"
                        )
                    else:
                        # Legacy: company has no record here at all.
                        # smtp_message_id stores the follow-up ID as original is unknown.
                        cursor.execute(f"""
                            INSERT INTO {tbl} (
                                company_id, recipient_email, recipient_name,
                                sent_at, status, smtp_message_id,
                                letter_date_1, letter_date_2, exported
                            ) VALUES (%s, %s, %s, NOW(), %s, %s, %s, %s, false)
                            RETURNING id
                        """, (
                            company_id, recipient_email, recipient_name,
                            status, smtp_message_id, letter_date_1, letter_date_2
                        ))
                        email_id = cursor.fetchone()[0]
                        self._db.sent_log.mirror_upsert(
                            cursor, profile_name, 'email', email_id, company_id, status
                        )

                self._db.connection.commit()
            except Exception:
                try:
                    self._db.connection.rollback()
                except Exception:
                    pass
                raise
            finally:
                cursor.close()

        logger.info(f"Followup sent for company {company_id}, threaded to {original_message_id}")
        return email_id

    def get_email_status(
        self, email_sent_id: int, profile_name: Optional[str] = None
    ) -> Optional[str]:
        """Return the current status of one emails_sent row, or None if absent.

        Used by followup senders to re-check a row right before sending: a
        reply may have been detected after the list was loaded. A row at sent_1
        is reported as ``'superseded'`` when the firm got a later mail, its
        followup included: it must not get another one.
        """
        tbl = table_name('emails_sent', profile_name)
        cursor = self._db.connection.cursor()
        try:
            cursor.execute(
                f"SELECT es.status, {latest_mail_condition(tbl)} FROM {tbl} es "
                f"LEFT JOIN companies c ON c.id = es.company_id WHERE es.id = %s",
                (email_sent_id,),
            )
            status, is_latest = cursor.fetchone() or (None, True)
            return status if is_latest or status != "sent_1" else "superseded"
        finally:
            cursor.close()

    def get_sent_statistics(self, profile_name: Optional[str] = None) -> Dict:
        """Get statistics about sent emails today"""
        try:
            tbl = table_name('emails_sent', profile_name)
            cursor = self._db.connection.cursor(cursor_factory=RealDictCursor)

            cursor.execute(f"""
                SELECT
                    COUNT(*) as total,
                    SUM(CASE WHEN status IN ('sent_1', 'sent_2') THEN 1 ELSE 0 END) as success,
                    SUM(CASE WHEN status = 'failed' THEN 1 ELSE 0 END) as failed,
                    MAX(sent_at) as last_sent_at
                FROM {tbl}
                WHERE DATE(sent_at) = CURRENT_DATE
            """)

            result = cursor.fetchone()
            cursor.close()

            if result:
                return dict(result)
            return {'total': 0, 'success': 0, 'failed': 0, 'last_sent_at': None}

        except Exception as e:
            logger.error(f"Failed to get sent statistics: {e}")
            return {'total': 0, 'success': 0, 'failed': 0, 'last_sent_at': None}

    def get_sent_emails(self, limit: int = 1000, profile_name: Optional[str] = None) -> List[Dict]:
        """Get sent emails for Tracking Tab"""
        tbl = table_name('emails_sent', profile_name)
        cursor = self._db.connection.cursor(cursor_factory=RealDictCursor)
        try:
            cursor.execute(f"""
                SELECT
                    es.id,
                    es.company_id,
                    es.sent_at,
                    es.status,
                    es.error_message,
                    es.smtp_message_id,
                    es.recipient_email  AS email_address,
                    es.recipient_name   AS company_name
                FROM {tbl} es
                ORDER BY es.sent_at DESC
                LIMIT %s
            """, (limit,))
            results = cursor.fetchall()
        finally:
            cursor.close()

        return [dict(row) for row in results]

    @staticmethod
    def _normalize_recipient(email: str) -> str:
        """Validate and normalise a recipient address for release queries.

        Args:
            email: Raw address as typed by the user.

        Returns:
            Trimmed, lower-cased address.

        Raises:
            ValueError: The address is blank or has no '@' — guarantees that a
                recipient-scoped DELETE can never degrade into a full wipe.
        """
        cleaned = (email or "").strip().lower()
        if not cleaned or "@" not in cleaned:
            raise ValueError(f"Invalid recipient address: {email!r}")
        return cleaned

    def _email_tables_with_keys(self, cursor) -> List[tuple]:
        """Return ``[(table_name, profile_key)]`` for every emails_sent table.

        Includes the legacy non-profile ``emails_sent`` table (keyed
        ``'__base__'``) when it exists, so pre-profile rows are covered too.

        Selection is by COLUMN presence, not by name: some installs carry
        hand-made ``emails_sent_*`` tables without a ``recipient_email``
        column. Those cannot hold rows addressed to anyone, and letting one
        reach the DELETE pass would abort the whole transaction.

        Args:
            cursor: Open cursor used for the catalog lookup.
        """
        cursor.execute(
            r"""
            SELECT c.relname
            FROM pg_catalog.pg_class c
            JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
            JOIN pg_catalog.pg_attribute a ON a.attrelid = c.oid
            WHERE n.nspname = 'public'
              AND c.relkind = 'r'
              AND a.attname = 'recipient_email'
              AND NOT a.attisdropped
              AND (c.relname = 'emails_sent' OR c.relname LIKE 'emails\_sent\_%')
            ORDER BY c.relname
            """
        )
        names = [row[0] for row in cursor.fetchall()]
        skipped = set(self._db.profile_tables.get_all_profile_table_names('emails_sent')) - set(names)
        if skipped:
            logger.debug(
                f"Recipient release: ignoring table(s) without recipient_email: "
                f"{', '.join(sorted(skipped))}"
            )
        return [
            (name, self._db.sent_log.BASE_KEY if name == 'emails_sent'
             else name[len('emails_sent') + 1:])
            for name in names
        ]

    def count_sends_to_recipient(self, email: str) -> Dict[str, int]:
        """Count sent-email records addressed to *email* across all profiles.

        Args:
            email: Recipient address; matched case- and whitespace-insensitively.

        Returns:
            ``{profile_key: row_count}`` for tables with at least one match.

        Raises:
            ValueError: The address is blank or has no '@'.
        """
        cleaned = self._normalize_recipient(email)
        counts: Dict[str, int] = {}
        cursor = self._db.connection.cursor()
        try:
            for tbl, key in self._email_tables_with_keys(cursor):
                # Savepoint per table: a single unreadable table (renamed,
                # dropped mid-scan) must not abort the whole PG transaction.
                try:
                    cursor.execute("SAVEPOINT count_recipient")
                    cursor.execute(
                        f"SELECT COUNT(*) FROM {tbl} "
                        f"WHERE LOWER(TRIM(recipient_email)) = %s",
                        (cleaned,),
                    )
                    found = cursor.fetchone()[0] or 0
                    cursor.execute("RELEASE SAVEPOINT count_recipient")
                except Exception as exc:
                    logger.warning(f"count_sends_to_recipient: skipping {tbl}: {exc}")
                    cursor.execute("ROLLBACK TO SAVEPOINT count_recipient")
                    continue
                if found:
                    counts[key] = found
        finally:
            cursor.close()
        return counts

    def delete_sends_to_recipient(self, email: str) -> Dict[str, int]:
        """Delete every sent-email record addressed to *email* (all profiles).

        The matching ``sent_log`` rows are removed in the SAME transaction —
        ``ensure_sent_log()`` only upserts and never prunes, so a leftover
        mirror row would keep the company excluded forever. Contact forms are
        never touched: they are really submitted even in test mode.

        Args:
            email: Recipient address; matched case- and whitespace-insensitively.

        Returns:
            ``{profile_key: rows_deleted}`` for every table that lost rows.

        Raises:
            ValueError: The address is blank or has no '@'.
        """
        cleaned = self._normalize_recipient(email)
        deleted: Dict[str, int] = {}
        with self._db.write_lock:
            cursor = self._db.connection.cursor()
            try:
                for tbl, key in self._email_tables_with_keys(cursor):
                    cursor.execute(
                        f"DELETE FROM {tbl} "
                        f"WHERE LOWER(TRIM(recipient_email)) = %s "
                        f"RETURNING id",
                        (cleaned,),
                    )
                    row_ids = [row[0] for row in cursor.fetchall()]
                    if not row_ids:
                        continue
                    deleted[key] = len(row_ids)
                    if self._db.sent_log.available():
                        cursor.execute(
                            "DELETE FROM sent_log WHERE profile_key = %s "
                            "AND channel = 'email' AND src_id = ANY(%s)",
                            (key, row_ids),
                        )
                self._db.connection.commit()
            except Exception:
                self._db.connection.rollback()
                raise
            finally:
                cursor.close()
        logger.info(
            f"Released sends to '{cleaned}': {sum(deleted.values())} rows "
            f"deleted across {len(deleted)} table(s)"
        )
        return deleted

    def get_pending_emails(self, profile_name: Optional[str] = None) -> List[Dict]:
        """
        Get all emails waiting for reply (status='sent_1' or 'sent_2').
        Used by IMAP worker to check for replies.
        """
        # Self-heal: first_sent_at is referenced below and was added later.
        if profile_name:
            self._db.profile_tables.ensure_profile_tables(profile_name)
        tbl = table_name('emails_sent', profile_name)
        cursor = self._db.connection.cursor(cursor_factory=RealDictCursor)
        try:
            cursor.execute(f"""
                SELECT
                    id,
                    company_id,
                    recipient_email,
                    recipient_name,
                    smtp_message_id,
                    followup_message_id,
                    sent_at,
                    COALESCE(first_sent_at, sent_at) AS first_sent_at,
                    status
                FROM {tbl}
                WHERE status IN ('sent_1', 'sent_2')
                AND smtp_message_id IS NOT NULL
                ORDER BY sent_at DESC
            """)
            results = cursor.fetchall()
        finally:
            cursor.close()

        return [dict(row) for row in results]

    #: Per-profile tables joined into one UNION ALL at a time. Postgres copes
    #: with far more, but a bounded statement keeps the plan and the error
    #: messages readable when a customer has hundreds of profiles.
    _PENDING_UNION_CHUNK = 60

    def get_pending_emails_all_profiles(
        self, profile_names: List[str]
    ) -> List[Dict]:
        """Pending rows of MANY profiles, each tagged with its ``profile_name``.

        One IMAP mailbox serves every profile whose firm addresses forward into
        it, so the periodic reply watch opens that mailbox once and matches it
        against the pending rows of all of them. Asking per profile would be one
        round trip *and* one ``ensure_profile_tables`` DDL check each — about two
        hundred statements per pass for this customer. This is one catalogue
        lookup plus one ``UNION ALL`` per chunk, and no DDL at all: tables that
        do not exist are simply left out.

        Args:
            profile_names: Profiles to include. Names that have no
                ``emails_sent_<profile>`` table yet are skipped silently —
                nothing was ever sent from them.

        Returns:
            Rows in the shape :meth:`get_pending_emails` returns, each carrying
            an extra ``profile_name`` so a match can be written back to the
            table it came from. ``id`` is only unique WITHIN a profile; see
            ``workers.reply_scanner.ReplyMatcher.record_key``.

        Raises:
            Exception: Propagated from psycopg2. A reply check that silently
                reports "nothing pending" is how a firm that answered gets a
                followup anyway, so this never swallows a failure.
        """
        if self._db.conn is None or not profile_names:
            return []

        # table -> the profile name to tag its rows with (first wins; two
        # profile names could sanitise to the same table).
        by_table: Dict[str, str] = {}
        for name in profile_names:
            table = table_name('emails_sent', name)
            by_table.setdefault(table, name)
        if not by_table:
            return []

        cursor = self._db.connection.cursor()
        try:
            cursor.execute(
                "SELECT tablename FROM pg_catalog.pg_tables "
                "WHERE schemaname = 'public' AND tablename = ANY(%s)",
                (list(by_table),),
            )
            existing = [row[0] for row in cursor.fetchall()]
            if not existing:
                return []
            # first_sent_at was added later; a table without it falls back to
            # sent_at rather than failing the whole statement.
            cursor.execute(
                "SELECT c.relname FROM pg_attribute a "
                "JOIN pg_class c ON c.oid = a.attrelid "
                "JOIN pg_namespace n ON n.oid = c.relnamespace "
                "WHERE n.nspname = 'public' AND a.attname = 'first_sent_at' "
                "AND NOT a.attisdropped AND c.relname = ANY(%s)",
                (existing,),
            )
            has_first_sent = {row[0] for row in cursor.fetchall()}
        finally:
            cursor.close()

        rows: List[Dict] = []
        cursor = self._db.connection.cursor(cursor_factory=RealDictCursor)
        try:
            for start in range(0, len(existing), self._PENDING_UNION_CHUNK):
                chunk = existing[start:start + self._PENDING_UNION_CHUNK]
                parts: List[str] = []
                params: List[str] = []
                for table in chunk:
                    first_sent = (
                        "COALESCE(first_sent_at, sent_at)"
                        if table in has_first_sent else "sent_at"
                    )
                    parts.append(
                        "SELECT %s::text AS profile_name, id, company_id, "
                        "recipient_email, recipient_name, smtp_message_id, "
                        f"followup_message_id, sent_at, {first_sent} AS first_sent_at, "
                        f"status FROM {table} "
                        "WHERE status IN ('sent_1', 'sent_2') "
                        "AND smtp_message_id IS NOT NULL"
                    )
                    params.append(by_table[table])
                cursor.execute(" UNION ALL ".join(parts), tuple(params))
                rows.extend(dict(row) for row in cursor.fetchall())
        finally:
            cursor.close()

        logger.debug(
            f"get_pending_emails_all_profiles: {len(rows)} row(s) "
            f"from {len(existing)} table(s)"
        )
        return rows
