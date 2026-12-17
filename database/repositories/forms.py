"""Contact forms: the analysis results (``contact_forms``) and the sends.

The sends go to the per-profile ``contact_forms_sent_<suffix>`` tables and
mirror themselves into ``sent_log`` through ``db.sent_log``.
"""

from __future__ import annotations

import json
import logging
from typing import TYPE_CHECKING, Dict, List, Optional

from psycopg2.extras import RealDictCursor

from database.filter_params import CampaignFilterParams
from database.profile_tables import table_name
from database.sql_filters import CampaignFilter, is_test_address
from shared.delivery_outcome import MAY_HAVE_ARRIVED

if TYPE_CHECKING:
    from database.connection import Database

logger = logging.getLogger(__name__)

#: The forms not to submit again: sent, or failed but possibly arrived.
_DONE = f"(status = 'sent' OR POSITION('{MAY_HAVE_ARRIVED}' IN error_message) = 1)"


def _newest_mail(emails_tbl: str) -> str:
    """SQL subquery ``es`` for a LATERAL join: the newest sent mail to the firm ``c``.

    Sent, that is: a failed mail after it does not undo it. A mail to a test
    address never reached the firm and does not count, unless it is the firm's
    own address: the one set in the app (the placeholder, lower case, or NULL)
    and those saved with the test campaigns (``is_test_address``), which still
    know an address changed since.
    """
    return f"""(
        SELECT * FROM {emails_tbl} mail
        WHERE company_id = c.id AND status IN ('sent_1', 'sent_2')
          AND (COALESCE(LOWER(mail.recipient_email) = LOWER(c.email), FALSE)
               OR NOT (COALESCE(LOWER(mail.recipient_email) = %s, FALSE)
                       OR {is_test_address("mail.recipient_email")}))
        ORDER BY sent_at DESC NULLS LAST, id DESC LIMIT 1
    ) es"""


def _may_be_contacted(emails_tbl: str) -> str:
    """SQL condition: this profile may still write to the firm ``c``.

    Not once it was blocked, has replied or its mail bounced, whatever was sent
    later. A failed mail with a Message-ID is one that bounced. A firm blocked
    after its mail keeps it as sent, so its campaigns are asked too.

    Args:
        emails_tbl: The profile's ``emails_sent`` table.

    Returns:
        The condition, with one placeholder for the profile's UUID.
    """
    return f"""NOT EXISTS (
        SELECT 1 FROM {emails_tbl} mail WHERE mail.company_id = c.id
          AND (mail.status IN ('blocked', 'in_process', 'replied')
               OR (mail.status = 'failed' AND mail.smtp_message_id IS NOT NULL))
    ) AND NOT EXISTS (
        SELECT 1 FROM scheduled_campaign_companies scc
        JOIN scheduled_campaigns sc ON sc.id = scc.scheduled_campaign_id
        WHERE scc.company_id = c.id AND scc.status = 'blocked_by_user' AND sc.profile_id = %s
    )"""


def _with_parsed_fields(rows: List[Dict]) -> List[Dict]:
    """Return the rows as dicts, ``form_fields`` parsed."""
    companies = []
    for row in rows:
        company = dict(row)
        if isinstance(company.get('form_fields'), str):
            try:
                company['form_fields'] = json.loads(company['form_fields'])
            except (ValueError, TypeError):
                company['form_fields'] = {}
        companies.append(company)
    return companies


class FormsRepository:
    """Contact-form preparation, selection and send records (``db.forms``).

    The preparer writes what it found on a website (``upsert_contact_form*``);
    the sender modes read the companies ready for a form
    (``get_companies_for_forms_*``) and record each result
    (``mark_form_result_atomic``); the Contact Forms and Tracking tabs read the
    statistics and the sent list.
    """

    def __init__(self, db: Database) -> None:
        """Bind to a database.

        Args:
            db: The connection owner; ``db.connection`` is read on every call.
        """
        self._db = db

    def mark_form_result_atomic(
        self,
        company_id: int,
        status: str,
        error_message: Optional[str] = None,
        skip_reason: Optional[str] = None,
        profile_name: Optional[str] = None,
    ) -> None:
        """Atomically record a contact form result.

        For 'sent' and 'failed' writes to the per-profile contact_forms_sent_<uuid>
        table so campaign filters skip this company.
        Skip statuses (skipped_*) are logged but do not write to tracking tables.
        """
        forms_tbl = table_name('contact_forms_sent', profile_name)
        with self._db.write_lock:
            cursor = self._db.connection.cursor()
            try:
                if status in ('sent', 'failed'):
                    cursor.execute(f"""
                        INSERT INTO {forms_tbl}
                            (company_id, sent_at, status, error_message)
                        VALUES (%s, NOW(), %s, %s)
                        RETURNING id
                    """, (company_id, status, error_message))
                    form_id = cursor.fetchone()[0]
                    self._db.sent_log.mirror_upsert(
                        cursor, profile_name, 'form', form_id, company_id, status
                    )

                self._db.connection.commit()
            except Exception as e:
                logger.error(f"mark_form_result_atomic failed for company {company_id}: {e}")
                try:
                    self._db.connection.rollback()
                except Exception:
                    pass
                raise
            finally:
                cursor.close()

        logger.info(
            f"Saved form submission for company {company_id}: "
            f"status={status}, skip_reason={skip_reason}"
        )

    def get_contact_forms_stats(self, profile_name: Optional[str] = None) -> dict:
        """
        Summary stats for the Contact Forms tab.
        Returns counts from contact_forms (preparation results) and
        contact_forms_sent (send results).
        """
        default = {'total': 0, 'ready': 0, 'no_form': 0, 'captcha': 0, 'js_only': 0, 'sent': 0}
        forms_tbl = table_name('contact_forms_sent', profile_name)
        cursor = self._db.connection.cursor(cursor_factory=RealDictCursor)
        try:
            cursor.execute("""
                SELECT
                    COUNT(*)                                                    AS total,
                    SUM(CASE WHEN status = 'ready'   THEN 1 ELSE 0 END)        AS ready,
                    SUM(CASE WHEN status = 'none'    THEN 1 ELSE 0 END)        AS no_form,
                    SUM(CASE WHEN status = 'captcha' THEN 1 ELSE 0 END)        AS captcha,
                    SUM(CASE WHEN status = 'js_only' THEN 1 ELSE 0 END)        AS js_only
                FROM contact_forms
            """)
            row = cursor.fetchone()
            stats = dict(row) if row else dict(default)

            cursor.execute(
                f"SELECT COUNT(*) AS sent FROM {forms_tbl} WHERE status = 'sent'"
            )
            r = cursor.fetchone()
            stats['sent'] = r['sent'] if r else 0

            return stats
        except Exception as e:
            logger.error(f"Failed to get contact forms stats: {e}")
            try:
                self._db.connection.rollback()
            except Exception:
                pass
            return default
        finally:
            cursor.close()

    def get_sent_forms(self, profile_name: Optional[str] = None) -> List[Dict]:
        """Get all sent contact forms for Tracking Tab"""
        tbl = table_name('contact_forms_sent', profile_name)
        cursor = self._db.connection.cursor(cursor_factory=RealDictCursor)

        cursor.execute(f"""
            SELECT
                cfs.id,
                cfs.company_id,
                cfs.sent_at,
                cfs.status,
                cfs.error_message,
                c.name    AS company_name,
                c.website
            FROM {tbl} cfs
            LEFT JOIN companies c ON c.id = cfs.company_id
            ORDER BY cfs.sent_at DESC
        """)

        results = cursor.fetchall()
        cursor.close()

        return [dict(row) for row in results]

    def get_companies_for_forms_preparer(
        self,
        limit: int,
        overwrite: bool = False,
        filter_countries: list | None = None,
        filter_industries: list | None = None,
    ) -> List[Dict]:
        """Companies not yet analysed by ContactFormPreparer — one row per unique website.

        Deduplicates by website: a website is skipped entirely if it already has a
        contact_forms row with a terminal status (anything except 'unknown'/'error').
        Results are propagated to all companies sharing the same website via
        ``upsert_contact_form_for_website``.

        Args:
            limit: Maximum number of unique websites to return.
            overwrite: When True, re-queue websites with stale contact_forms records.
            filter_countries: Optional list of ISO country codes to restrict to.
            filter_industries: Optional list of industry tag strings to restrict to.
        """
        cursor = self._db.connection.cursor(cursor_factory=RealDictCursor)

        not_in_clause = (
            ""
            if overwrite
            else """AND c.website NOT IN (
                  SELECT DISTINCT website FROM contact_forms
                  WHERE status NOT IN ('unknown', 'error')
              )"""
        )

        params: list = []
        extra_clauses = ""

        if filter_countries:
            placeholders = ",".join(["%s"] * len(filter_countries))
            extra_clauses += f" AND c.country IN ({placeholders})"
            params.extend(filter_countries)

        if filter_industries:
            sub = " OR ".join("LOWER(c.industry) LIKE LOWER(%s)" for _ in filter_industries)
            extra_clauses += f" AND ({sub})"
            params.extend(filter_industries)

        params.append(limit)

        cursor.execute(f"""
            SELECT MIN(c.id) AS id, MIN(c.name) AS name, c.website, MIN(c.city) AS city
            FROM companies c
            WHERE c.website IS NOT NULL
              AND c.website != ''
              AND (c.junk_website IS NULL OR c.junk_website != TRUE)
              {not_in_clause}
              {extra_clauses}
            GROUP BY c.website
            ORDER BY MIN(c.id)
            LIMIT %s
        """, params)

        results = cursor.fetchall()
        cursor.close()

        logger.info(f"Loaded {len(results)} unique websites for forms preparer")
        return [dict(row) for row in results]

    def get_companies_for_forms_sender(
        self,
        limit: int,
        profile_name: Optional[str] = None,
    ) -> List[Dict]:
        """
        Companies ready for contact form submission (status='ready').

        Excludes companies whose form was sent, or may have arrived, according
        to the profile-specific contact_forms_sent table, and those whose mail
        never arrived or that must not be contacted (``_may_be_contacted``).
        form_fields is returned as a parsed dict. ``final_url`` (where the
        homepage redirects to, if elsewhere) is part of the firm's own site.
        """
        emails_tbl = table_name('emails_sent', profile_name)
        forms_tbl = table_name('contact_forms_sent', profile_name)
        cursor = self._db.connection.cursor(cursor_factory=RealDictCursor)

        cursor.execute(f"""
            SELECT c.name, c.city, c.ceo_name, c.ceo_gender,
                   cf.company_id, cf.website, c.final_url, cf.contact_page_url,
                   cf.form_action, cf.form_method, cf.form_fields,
                   cf.has_captcha, cf.is_js_only, cf.prepared_at
            FROM contact_forms cf
            INNER JOIN companies c ON c.id = cf.company_id
            LEFT JOIN LATERAL {_newest_mail(emails_tbl)} ON TRUE
            WHERE cf.status = 'ready'
              AND (es.id IS NOT NULL OR NOT EXISTS (
                  SELECT 1 FROM {emails_tbl} WHERE company_id = c.id))
              AND {_may_be_contacted(emails_tbl)}
              AND cf.company_id NOT IN (
                  SELECT DISTINCT company_id FROM {forms_tbl}
                  WHERE {_DONE}
              )
            ORDER BY cf.company_id
            LIMIT %s
        """, (None, profile_name, limit))

        results = cursor.fetchall()
        cursor.close()

        companies = _with_parsed_fields(results)
        logger.info(f"Loaded {len(companies)} companies for forms sender")
        return companies

    def get_companies_for_forms_start(
        self,
        params: CampaignFilterParams,
        limit: int = 300,
    ) -> List[Dict]:
        """Load companies for Contact Form Start mode — ready forms come first.

        Companies with ``cf.status='ready'`` are ordered before others so the
        sender can process already-prepared forms immediately.
        ``form_fields`` is returned as a parsed dict; ``final_url`` as in
        :meth:`get_companies_for_forms_sender`.

        Args:
            params: Filter configuration (profile UUID, geo filters, require_ceo).
                    Dedup settings are not applied here.
            limit: Maximum number of companies to return.
        """
        profile_name = params.profile_name
        emails_tbl = table_name('emails_sent', profile_name)
        forms_tbl = table_name('contact_forms_sent', profile_name)
        cursor = self._db.connection.cursor(cursor_factory=RealDictCursor)

        geo_cond, geo_sql_params = CampaignFilter.geo_filters(
            countries=params.filter_countries,
            plz_list=params.filter_plz_list,
            city_tags=params.filter_city_tags,
            industry_tags=params.filter_industry_tags,
        )
        geo_clause = f" AND {geo_cond}" if geo_cond else ""

        # CEO filter — mirrors BaseFormsRule / RequireCEORule in FilterEngine.
        _bad_ceo = "('', 'unavailable', 'unbekannt', 'unknown')"
        ceo_clause = (
            "AND c.ceo_name IS NOT NULL "
            f"AND LOWER(TRIM(c.ceo_name)) NOT IN {_bad_ceo} "
            "AND c.ceo_gender IS NOT NULL "
            "AND c.ceo_gender != '' "
        ) if params.require_ceo else ""

        cursor.execute(f"""
            SELECT c.name, c.city, c.ceo_name, c.ceo_gender,
                   c.id AS company_id, c.website, c.final_url,
                   cf.status AS form_status, cf.prepared_at,
                   cf.contact_page_url, cf.form_action, cf.form_method,
                   cf.form_fields, cf.has_captcha, cf.is_js_only
            FROM companies c
            LEFT JOIN contact_forms cf ON cf.company_id = c.id
            WHERE c.website IS NOT NULL
              AND c.website != ''
              AND (c.junk_website IS NULL OR c.junk_website = FALSE)
              {ceo_clause}
              AND c.id NOT IN (
                  SELECT DISTINCT company_id FROM {forms_tbl}
                  WHERE {_DONE}
              )
              AND c.id NOT IN (
                  SELECT DISTINCT company_id FROM {emails_tbl}
              )
              {geo_clause}
            ORDER BY CASE WHEN cf.status = 'ready' THEN 0 ELSE 1 END, c.id
            LIMIT %s
        """, (*geo_sql_params, limit))

        results = cursor.fetchall()
        cursor.close()

        companies = _with_parsed_fields(results)
        logger.info(f"Loaded {len(companies)} companies for forms start mode")
        return companies

    def get_companies_for_forms_fast(
        self,
        profile_name: Optional[str] = None,
        limit: int = 500,
        test_address: str = "",
    ) -> list:
        """Load companies for the Forms Fast Send tab, each once.

        Those with a ready form that got a mail from this profile, that got
        no form from it yet and may be contacted (``_may_be_contacted``). KI text,
        letter dates and recipient come from that mail, so the form matches the letter.
        A mail to a test address does not count (``_newest_mail``).

        Args:
            profile_name: Profile UUID for per-profile table routing.
            limit:        Maximum rows to return.
            test_address: The test address set in the app now; any case, blank = none.

        Returns:
            Company dicts with ``ki_url_text``, ``datum_schreiben_1``, ``datum_schreiben_2``
            and ``final_url`` (as in :meth:`get_companies_for_forms_sender`).
        """
        email_tbl = table_name('emails_sent', profile_name)
        form_tbl  = table_name('contact_forms_sent', profile_name)
        test = test_address.strip().lower() or None

        cursor = self._db.connection.cursor(cursor_factory=RealDictCursor)
        try:
            cursor.execute(f"""
                SELECT c.id AS company_id, c.name, c.city, c.ceo_name, c.ceo_gender, c.website,
                       c.final_url,
                       cf.status AS form_status, cf.prepared_at, cf.contact_page_url,
                       cf.form_action, cf.form_method, cf.form_fields,
                       cf.has_captcha, cf.is_js_only,
                       es.ki_text AS ki_url_text, es.recipient_name AS firma,
                       es.letter_date_1 AS datum_schreiben_1,
                       es.letter_date_2 AS datum_schreiben_2
                FROM companies c
                INNER JOIN contact_forms cf ON cf.company_id = c.id
                CROSS JOIN LATERAL {_newest_mail(email_tbl)}
                WHERE cf.status = 'ready'
                  AND {_may_be_contacted(email_tbl)}
                  AND (c.junk_website IS NULL OR c.junk_website = FALSE)
                  AND c.id NOT IN (SELECT company_id FROM {form_tbl} WHERE {_DONE})
                ORDER BY es.sent_at DESC
                LIMIT %s
            """, (test, profile_name, limit))
            companies = _with_parsed_fields(cursor.fetchall())
        finally:
            cursor.close()
        logger.info(f"Loaded {len(companies)} companies for forms fast mode (profile={profile_name!r})")
        return companies

    def upsert_contact_form(self, company_id: int, data: dict) -> None:
        """
        Insert or update a contact_forms record for the given company.

        data keys: website, status, prepared_at, contact_page_url,
                   form_action, form_method, form_fields (dict),
                   has_captcha (bool), is_js_only (bool)
        """
        form_fields = json.dumps(data.get('form_fields') or {})

        cursor = self._db.connection.cursor()

        cursor.execute("""
            INSERT INTO contact_forms
                (company_id, website, status, prepared_at, contact_page_url,
                 form_action, form_method, form_fields, has_captcha, is_js_only, updated_at)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, NOW())
            ON CONFLICT (company_id) DO UPDATE SET
                website          = EXCLUDED.website,
                status           = EXCLUDED.status,
                prepared_at      = EXCLUDED.prepared_at,
                contact_page_url = EXCLUDED.contact_page_url,
                form_action      = EXCLUDED.form_action,
                form_method      = EXCLUDED.form_method,
                form_fields      = EXCLUDED.form_fields,
                has_captcha      = EXCLUDED.has_captcha,
                is_js_only       = EXCLUDED.is_js_only,
                updated_at       = NOW()
        """, (
            company_id,
            data.get('website'),
            data.get('status'),
            data.get('prepared_at'),
            data.get('contact_page_url'),
            data.get('form_action'),
            data.get('form_method'),
            form_fields,
            data.get('has_captcha', False),
            data.get('is_js_only', False),
        ))

        self._db.connection.commit()
        cursor.close()

        logger.info(f"Upserted contact_form for company {company_id} (status={data.get('status')})")

    def upsert_contact_form_for_website(self, website: str, data: dict) -> int:
        """Insert or update contact_forms rows for ALL companies with the given website.

        Uses a single INSERT ... SELECT to atomically write one contact_form row
        per company that shares the website, propagating the analysis result.

        Args:
            website: Exact website URL; all companies.website = website receive a row.
            data: Dict with keys: status, prepared_at, contact_page_url,
                  form_action, form_method, form_fields (dict),
                  has_captcha (bool), is_js_only (bool).

        Returns:
            Number of contact_forms rows inserted/updated.
        """
        import json as _json
        status = data.get("status", "unknown")
        form_fields = _json.dumps(data.get("form_fields") or {})
        has_captcha = bool(data.get("has_captcha"))
        is_js_only = bool(data.get("is_js_only"))
        # form_method / status are VARCHAR(10) / VARCHAR(20): clamp so an
        # over-long AI value can never abort the write (see clip_col).
        form_method = data.get("form_method")
        if isinstance(form_method, str) and len(form_method) > 10:
            form_method = form_method[:10]
        if isinstance(status, str) and len(status) > 20:
            status = status[:20]

        cursor = self._db.connection.cursor()
        try:
            cursor.execute(
                """
                INSERT INTO contact_forms
                    (company_id, website, status, prepared_at, contact_page_url,
                     form_action, form_method, form_fields, has_captcha, is_js_only,
                     updated_at)
                SELECT id, %s, %s, %s, %s, %s, %s, %s::jsonb, %s, %s, NOW()
                FROM companies WHERE website = %s
                ON CONFLICT (company_id) DO UPDATE SET
                    website = EXCLUDED.website,
                    status = EXCLUDED.status,
                    prepared_at = EXCLUDED.prepared_at,
                    contact_page_url = EXCLUDED.contact_page_url,
                    form_action = EXCLUDED.form_action,
                    form_method = EXCLUDED.form_method,
                    form_fields = EXCLUDED.form_fields,
                    has_captcha = EXCLUDED.has_captcha,
                    is_js_only = EXCLUDED.is_js_only,
                    updated_at = EXCLUDED.updated_at
                """,
                (
                    website,
                    status,
                    data.get("prepared_at"),
                    data.get("contact_page_url"),
                    data.get("form_action"),
                    form_method,
                    form_fields,
                    has_captcha,
                    is_js_only,
                    website,
                ),
            )
            count = cursor.rowcount
            self._db.connection.commit()
        except Exception:
            self._db.connection.rollback()
            raise
        finally:
            cursor.close()
        logger.info(
            f"Upserted contact_form for {count} companies with website={website} (status={status})"
        )
        return count
