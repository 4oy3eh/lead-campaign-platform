"""Company rows: lookups, imports (OSM, e-mail leads) and single-field writes.

Covers the ``companies`` table outside the enrichment pipelines (those live in
``enrichment.py``): autocomplete and counts for the filter widgets, the OSM
import and its ID backfill, the e-mail lead import with its re-labelling and
undo, the Impressum name fix, and the full rows a campaign sends to.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Optional

from database.sql_filters import CampaignFilter, clip_col

if TYPE_CHECKING:
    from database.connection import Database

logger = logging.getLogger(__name__)


class CompaniesRepository:
    """Reads and writes of ``companies`` rows (``db.companies``).

    Attributes:
        IMPORT_COLUMNS: Columns the e-mail lead import may write.
    """

    def __init__(self, db: Database) -> None:
        """Bind to a database.

        Args:
            db: The connection owner; ``db.connection`` is read on every call.
        """
        self._db = db

    _AUTOCOMPLETE_COLUMNS: frozenset = frozenset({"city", "industry", "country", "source"})

    def get_distinct_values(
        self,
        column: str,
        pattern: str,
        limit: int = 15,
    ) -> list[str]:
        """Return distinct non-empty values of *column* matching *pattern*.

        Args:
            column: Column name — must be 'city' or 'industry'.
            pattern: LIKE pattern including wildcards, e.g. '%Berlin%'.
            limit: Maximum rows to return.

        Returns:
            Sorted list of matching string values, empty list on error.

        Raises:
            ValueError: If *column* is not in the allowed whitelist.
        """
        if column not in self._AUTOCOMPLETE_COLUMNS:
            raise ValueError(f"Column '{column}' is not allowed for autocomplete.")
        if self._db.conn is None:
            return []
        try:
            cursor = self._db.connection.cursor()
            cursor.execute(
                f"SELECT DISTINCT {column} FROM companies"
                f" WHERE {column} IS NOT NULL AND {column} != ''"
                f" AND LOWER({column}) LIKE LOWER(%s)"
                f" ORDER BY {column} LIMIT %s",
                (pattern, limit),
            )
            return [row[0] for row in cursor.fetchall()]
        except Exception as exc:
            logger.error(f"get_distinct_values failed: {exc}")
            return []

    def count_companies_with_filters(
        self,
        filter_countries: list[str] | None = None,
        filter_plz_list: list[str] | None = None,
        filter_city_tags: list[str] | None = None,
        filter_industry_tags: list[str] | None = None,
        filter_source_tags: list[str] | None = None,
    ) -> int:
        """Count companies matching geo/industry/source filters (no sent-exclusion).

        Args:
            filter_countries: ISO country codes, e.g. ['DE', 'AT'].
            filter_plz_list: Exact 5-digit PLZ values.
            filter_city_tags: LIKE patterns for city, e.g. ['%München%'].
            filter_industry_tags: LIKE patterns for industry, e.g. ['%Bau%'].
            filter_source_tags: Exact source values, e.g. ['verbaende.com'].

        Returns:
            Integer count, 0 on any error.
        """
        if self._db.conn is None:
            return 0
        try:
            geo_cond, geo_params = CampaignFilter.geo_filters(
                countries=filter_countries,
                plz_list=filter_plz_list,
                city_tags=filter_city_tags,
                industry_tags=filter_industry_tags,
                source_tags=filter_source_tags,
            )
            where = f"WHERE {geo_cond}" if geo_cond else ""
            cursor = self._db.connection.cursor()
            cursor.execute(f"SELECT COUNT(*) FROM companies c {where}", geo_params)
            row = cursor.fetchone()
            return row[0] if row else 0
        except Exception as exc:
            logger.error(f"count_companies_with_filters failed: {exc}")
            return 0

    def upsert_company_from_osm(
        self, company: dict, skip_existing: bool = True
    ) -> str:
        """Insert a company scraped from OpenStreetMap.

        Does NOT update existing rows — OSM data must not overwrite manually
        enriched values (CEO, email, contact form, etc.).
        When a match is found by name+PLZ and the incoming record has an osm_id,
        the osm_id is backfilled onto the existing row.

        Args:
            company: Dict with keys: osm_id, name, address, plz, city, phone,
                website, email, industry, country, source.
            skip_existing: When True, silently skip if osm_id or name+PLZ already
                exists. osm_id check takes priority over name+PLZ.

        Returns:
            'saved' if inserted, 'skipped' if already present, 'error' on failure.
        """
        if self._db.conn is None:
            return "error"

        _ALLOWED = frozenset({
            "osm_id", "name", "address", "plz", "city", "phone", "website",
            "email", "industry", "country", "source", "district",
        })
        fields = {k: v for k, v in company.items() if k in _ALLOWED and v is not None}
        if not fields.get("name"):
            return "skipped"

        osm_id = company.get("osm_id")

        try:
            cursor = self._db.connection.cursor()

            if skip_existing:
                # Priority 1: check by osm_id (exact, reliable)
                if osm_id is not None:
                    cursor.execute(
                        "SELECT id FROM companies WHERE osm_id = %s",
                        (osm_id,),
                    )
                    if cursor.fetchone():
                        return "skipped"

                # Priority 2: fallback to name+PLZ; backfill osm_id if found
                if fields.get("name") and fields.get("plz"):
                    cursor.execute(
                        "SELECT id FROM companies WHERE name = %s AND plz = %s",
                        (fields["name"], fields["plz"]),
                    )
                    row = cursor.fetchone()
                    if row:
                        if osm_id is not None:
                            cursor.execute(
                                "UPDATE companies SET osm_id = %s WHERE id = %s",
                                (osm_id, row[0]),
                            )
                            self._db.connection.commit()
                        return "skipped"

            col_str = ", ".join(fields.keys())
            ph_str = ", ".join(["%s"] * len(fields))
            cursor.execute(
                f"INSERT INTO companies ({col_str}) VALUES ({ph_str})",
                list(fields.values()),
            )
            self._db.connection.commit()
            return "saved"
        except Exception as exc:
            logger.error(f"upsert_company_from_osm failed: {exc}")
            try:
                self._db.connection.rollback()
            except Exception:
                pass
            return "error"

    # ------------------------------------------------------------------
    # E-mail lead import (DB Tools -> Import (E-Mails))
    # ------------------------------------------------------------------

    #: Columns the e-mail lead import may write. The address and the source come
    #: from the user, everything else from the scrape
    #: (:mod:`workers.email_lead_import_worker`); anything outside this set is
    #: ignored rather than trusted into SQL.
    IMPORT_COLUMNS: frozenset = frozenset({
        "name", "website", "email", "source", "ceo_name", "ceo_gender",
        "phone", "address", "plz", "city", "country", "industry",
        "industry_ai_category", "industry_ai_subcategory", "impressum_url",
        "final_url",
    })

    def find_existing_companies(
        self, hosts: list[str], emails: list[str]
    ) -> tuple[dict, dict]:
        """Look up companies matching the given website hosts or e-mails.

        Used by the e-mail lead import to drop addresses the database already
        holds *before* their sites are scraped.

        Matching is done on the bare host (scheme and ``www.`` stripped, path
        dropped), so ``http://muster.de/impressum`` recognises a stored
        ``https://www.muster.de``. That costs a full scan of ``companies`` -
        deliberate: a manual import happens rarely, and an index-friendly
        comparison would miss exactly the spelling differences this is for.

        Args:
            hosts: Bare lowercase hostnames from the file.
            emails: Lowercase e-mail addresses from the file.

        Returns:
            ``(by_host, by_email)`` - each maps the key to the ``companies.id``
            of the first match. Empty dicts when nothing matches or on error.
        """
        if self._db.conn is None or (not hosts and not emails):
            return {}, {}

        host_expr = (
            "split_part("
            "regexp_replace(LOWER(c.website), '^(https?://)?(www[.])?', ''), '/', 1)"
        )
        try:
            cursor = self._db.connection.cursor()
            cursor.execute(
                f"""
                SELECT c.id, {host_expr} AS host, LOWER(c.email) AS mail
                FROM companies c
                WHERE (c.website IS NOT NULL AND c.website != ''
                       AND {host_expr} = ANY(%s))
                   OR (c.email IS NOT NULL AND c.email != ''
                       AND LOWER(c.email) = ANY(%s))
                """,
                (list(hosts), list(emails)),
            )
            by_host: dict = {}
            by_email: dict = {}
            for row in cursor.fetchall():
                company_id, host, mail = row[0], row[1], row[2]
                if host and host not in by_host:
                    by_host[host] = company_id
                if mail and mail not in by_email:
                    by_email[mail] = company_id
            cursor.close()
            return by_host, by_email
        except Exception as exc:
            logger.error(f"find_existing_companies failed: {exc}")
            try:
                self._db.connection.rollback()
            except Exception:
                pass
            return {}, {}

    def insert_email_lead(self, fields: dict) -> int:
        """Insert one scraped e-mail lead into ``companies`` and return its id.

        Called once per company by the e-mail lead import, after the site has
        been scraped: the row is written complete (name, website, address, CEO,
        industry), never as a placeholder that a later pass has to finish. A
        lead that failed any stage is not passed here at all — it is dropped.

        ``unified_checked_at`` is stamped because the scrape that produced these
        fields *is* a unified enrichment pass; without the stamp the next
        enrichment run would immediately fetch the same site again.

        Args:
            fields: Column → value, keys limited to :data:`IMPORT_COLUMNS`
                (anything else is dropped). ``name`` and ``source`` must be
                present and non-empty.

        Returns:
            The new company id, or 0 when the insert failed.

        Raises:
            ValueError: If *fields* has no name or no source.
        """
        if self._db.conn is None:
            return 0

        clean = {
            key: clip_col(key, value) for key, value in (fields or {}).items()
            if key in self.IMPORT_COLUMNS and value not in (None, "")
        }
        if not clean.get("name") or not clean.get("source"):
            raise ValueError("E-mail lead without name or source")

        columns = sorted(clean)
        col_sql = ", ".join(columns)
        ph_sql = ", ".join(["%s"] * len(columns))
        cursor = self._db.connection.cursor()
        try:
            cursor.execute(
                f"INSERT INTO companies ({col_sql}, unified_checked_at) "
                f"VALUES ({ph_sql}, NOW()) RETURNING id",
                [clean[c] for c in columns],
            )
            company_id = int(cursor.fetchone()[0])
            self._db.connection.commit()
            return company_id
        except Exception as exc:
            logger.error(
                f"insert_email_lead failed for {clean.get('email', '?')}: {exc}"
            )
            try:
                self._db.connection.rollback()
            except Exception:
                pass
            return 0
        finally:
            cursor.close()

    def get_company_sources(self, ids: list[int]) -> dict[int, Optional[str]]:
        """Return the current ``companies.source`` of each given company.

        Used by the e-mail lead import for the companies a list names that the
        database already has, so the user can decide which of them move to the
        list's source.

        Args:
            ids: Company ids.

        Returns:
            ``{company_id: source}``; ids that no longer exist are omitted.

        Raises:
            psycopg2.Error: If the query fails. The caller decides whether that
                ends anything — for the import it only means no offer is made.
        """
        if self._db.conn is None or not ids:
            return {}
        cursor = self._db.connection.cursor()
        try:
            cursor.execute(
                "SELECT id, source FROM companies WHERE id = ANY(%s)",
                (sorted({int(i) for i in ids}),),
            )
            return {int(row[0]): row[1] for row in cursor.fetchall()}
        except Exception:
            self._db.connection.rollback()
            raise
        finally:
            cursor.close()

    def replace_company_sources(
        self, changes: list[tuple[int, Optional[str], Optional[str]]]
    ) -> list[int]:
        """Set ``companies.source`` per company, only where it is still as expected.

        Both directions of the e-mail import's re-labelling go through here:
        forward (``osm`` → the list's source) and its undo (back to ``osm``).
        The expected old value sits in the WHERE clause, so a row whose source
        was changed by someone else in between is left alone instead of being
        overwritten with a stale value.

        Args:
            changes: ``(company_id, expected_old_source, new_source)`` triples.
                None stands for an empty source.

        Returns:
            Ids of the rows that were actually changed.

        Raises:
            psycopg2.Error: If the update fails; nothing is changed then.
        """
        if self._db.conn is None or not changes:
            return []
        ids = [int(change[0]) for change in changes]
        old = [change[1] for change in changes]
        new = [change[2] for change in changes]
        cursor = self._db.connection.cursor()
        try:
            cursor.execute(
                """
                UPDATE companies AS c SET source = v.new_source
                FROM unnest(%s::bigint[], %s::text[], %s::text[])
                     AS v(id, old_source, new_source)
                WHERE c.id = v.id
                  AND c.source IS NOT DISTINCT FROM v.old_source
                RETURNING c.id
                """,
                (ids, old, new),
            )
            changed = sorted(int(row[0]) for row in cursor.fetchall())
            self._db.connection.commit()
            return changed
        except Exception:
            self._db.connection.rollback()
            raise
        finally:
            cursor.close()

    def delete_imported_companies(self, ids: list[int]) -> tuple[int, int]:
        """Delete companies again - the undo of a lead import.

        A company that has already been written to cannot be deleted: a
        sent-mail row references it, and removing it would tear a hole in the
        campaign history. Those rows are reported back instead of being forced.

        Args:
            ids: Company ids to remove.

        Returns:
            ``(deleted, kept)`` - how many rows went and how many stayed
            because something already references them.
        """
        if self._db.conn is None or not ids:
            return 0, 0

        cursor = self._db.connection.cursor()
        try:
            cursor.execute(
                "DELETE FROM companies WHERE id = ANY(%s) RETURNING id",
                (list(ids),),
            )
            deleted = len(cursor.fetchall())
            self._db.connection.commit()
            return deleted, len(ids) - deleted
        except Exception as exc:
            # Almost always a foreign key from emails_sent_* / contact_forms_*:
            # the company was contacted between import and undo. Fall back to
            # deleting what can still go, one row at a time.
            logger.warning(f"Bulk undo failed ({exc}); retrying row by row")
            try:
                self._db.connection.rollback()
            except Exception:
                pass
            deleted = 0
            for company_id in ids:
                try:
                    cursor.execute(
                        "DELETE FROM companies WHERE id = %s", (company_id,)
                    )
                    self._db.connection.commit()
                    deleted += 1
                except Exception:
                    try:
                        self._db.connection.rollback()
                    except Exception:
                        pass
            return deleted, len(ids) - deleted
        finally:
            cursor.close()

    def update_company_name_from_impressum(
        self, company_id: int, new_name: str, website_variants: list[str]
    ) -> tuple[str, str]:
        """Replace a weak OSM company name with the one read off its Impressum.

        `companies.name` fills the DIN 5008 recipient block and names the PDF
        attachment, so the whole safety gate sits in the WHERE clause rather
        than in the caller: no code path can rename a company that fails it,
        and the check cannot race a concurrent enrichment.

        The gate admits a row only when

        * it came from OpenStreetMap (``source LIKE 'osm%'``) — names from
          discovery, ``verbaende.com`` and the scrapers come from better
          sources and are left alone;
        * **exactly one company sits on that website**. This is what keeps the
          chain sites out: ``vertretung.allianz.de`` carries 164 rows with 96
          distinct agency names, and the Impressum of such a site describes the
          group, never the individual business.

        Deliberately *not* routed through
        :meth:`update_company_unified_enrichment`, whose
        ``WHERE website = %s`` broadcasts every column to all rows sharing the
        site — the exact behaviour this method exists to avoid.

        Args:
            company_id: Row to rename.
            new_name: Already-validated name (see
                :func:`enrichment.company_name.decide_company_name`).
            website_variants: URL spellings that denote the same site, from
                :func:`enrichment.company_name.website_variants`; used to count
                the site's owners across ``http``/``https``/``www`` forms.

        Returns:
            Tuple ``(outcome, previous_name)`` where *outcome* is ``'updated'``,
            ``'skipped'`` (gate refused) or ``'error'``.
        """
        if self._db.conn is None or not company_id or not (new_name or "").strip():
            return "skipped", ""

        cursor = self._db.connection.cursor()
        try:
            cursor.execute(
                "SELECT name FROM companies WHERE id = %s", (int(company_id),)
            )
            row = cursor.fetchone()
            if row is None:
                return "skipped", ""
            previous_name = row[0] or ""

            # NOTE: psycopg2 reads '%' as a placeholder marker, so the LIKE
            # literal has to be doubled.
            cursor.execute(
                """
                UPDATE companies c SET name = %s
                WHERE c.id = %s
                  AND c.source ILIKE 'osm%%'
                  AND (
                        SELECT count(*) FROM companies x
                        WHERE x.website = c.website
                           OR x.website = ANY(%s)
                      ) = 1
                  AND c.name IS DISTINCT FROM %s
                """,
                (new_name, int(company_id), list(website_variants or []), new_name),
            )
            updated = cursor.rowcount
            self._db.connection.commit()
            return ("updated" if updated else "skipped"), previous_name
        except Exception as exc:
            logger.error(f"update_company_name_from_impressum failed: {exc}")
            try:
                self._db.connection.rollback()
            except Exception:
                pass
            return "error", ""
        finally:
            cursor.close()

    def get_companies_without_osm_id(self) -> list[dict]:
        """Return companies imported from OSM that still lack an osm_id.

        Used by the OSM ID backfill enrichment mode.

        Returns:
            List of dicts with keys: id, name, plz.
        """
        if self._db.conn is None:
            return []
        from psycopg2.extras import RealDictCursor
        cursor = self._db.connection.cursor(cursor_factory=RealDictCursor)
        cursor.execute(
            "SELECT id, name, plz, address FROM companies "
            "WHERE source = 'osm' AND osm_id IS NULL AND plz IS NOT NULL "
            "ORDER BY plz, id"
        )
        rows = cursor.fetchall()
        cursor.close()
        return [dict(r) for r in rows]

    def get_companies_without_website(self, limit: int = 0) -> list[dict]:
        """Return companies where website is NULL or empty string.

        Used by the Website Finder enrichment mode.

        Args:
            limit: Max rows to return. 0 means no limit.

        Returns:
            List of dicts with keys: id, name, city, country.
        """
        if self._db.conn is None:
            return []
        if not isinstance(limit, int) or limit < 0:
            raise ValueError(f"limit must be a non-negative int, got {limit!r}")
        from psycopg2.extras import RealDictCursor
        cursor = self._db.connection.cursor(cursor_factory=RealDictCursor)
        try:
            if limit > 0:
                cursor.execute(
                    "SELECT id, name, city, country FROM companies "
                    "WHERE (website IS NULL OR website = '') "
                    "ORDER BY id LIMIT %s",
                    (limit,),
                )
            else:
                cursor.execute(
                    "SELECT id, name, city, country FROM companies "
                    "WHERE (website IS NULL OR website = '') "
                    "ORDER BY id"
                )
            rows = cursor.fetchall()
        finally:
            cursor.close()
        return [dict(r) for r in rows]

    def update_company_website(self, company_id: int, website: str) -> None:
        """Set the website field for a single company.

        Args:
            company_id: Primary key of the companies row.
            website: URL string to store (should start with http/https).
        """
        if self._db.conn is None:
            return
        cursor = self._db.connection.cursor()
        cursor.execute(
            "UPDATE companies SET website = %s WHERE id = %s",
            (website, company_id),
        )
        self._db.connection.commit()
        cursor.close()

    def set_company_osm_id(self, company_id: int, osm_id: int) -> None:
        """Write the OSM element ID to a company row.

        Args:
            company_id: Internal companies.id primary key.
            osm_id: OSM node / way ID to store.
        """
        if self._db.conn is None:
            return
        cursor = self._db.connection.cursor()
        cursor.execute(
            "UPDATE companies SET osm_id = %s WHERE id = %s",
            (osm_id, company_id),
        )
        self._db.connection.commit()
        cursor.close()

    def update_company_from_osm_match(self, company_id: int, data: dict) -> None:
        """Update company fields discovered during OSM ID backfill.

        Always overwrites: country.
        Fills only if NULL: city, phone, email, industry.
        Website: overwrites if OSM has one and (our website IS NULL or junk_website=TRUE),
        and resets junk_website to FALSE in that case.

        Args:
            company_id: Primary key of the companies row.
            data: Dict with optional keys: country, city, phone, website, email, industry.
        """
        if self._db.conn is None:
            return
        cursor = self._db.connection.cursor()
        cursor.execute(
            """
            UPDATE companies SET
                country      = CASE WHEN %(country)s IS NOT NULL THEN %(country)s ELSE country END,
                city         = COALESCE(city, %(city)s),
                phone        = COALESCE(phone, %(phone)s),
                website      = CASE
                                   WHEN %(website)s IS NOT NULL
                                        AND (website IS NULL OR junk_website = TRUE)
                                   THEN %(website)s
                                   ELSE website
                               END,
                junk_website = CASE
                                   WHEN %(website)s IS NOT NULL AND junk_website = TRUE
                                   THEN FALSE
                                   ELSE junk_website
                               END,
                email        = COALESCE(email, %(email)s),
                industry     = COALESCE(industry, %(industry)s)
            WHERE id = %(company_id)s
            """,
            {
                "country":    data.get("country"),
                "city":       data.get("city"),
                "phone":      data.get("phone"),
                "website":    data.get("website"),
                "email":      data.get("email"),
                "industry":   data.get("industry"),
                "company_id": company_id,
            },
        )
        self._db.connection.commit()
        cursor.close()

    def get_companies_by_ids(self, ids: list[int], limit: int = 300) -> "list[dict]":
        """Fetch full company data for a specific list of IDs.

        Args:
            ids: Company IDs to fetch.
            limit: Hard upper bound.

        Returns:
            List of company dicts ordered by ID. Empty on error.
        """
        from psycopg2.extras import RealDictCursor

        if self._db.conn is None or not ids:
            return []
        try:
            target = ids[:limit]
            cur = self._db.connection.cursor(cursor_factory=RealDictCursor)
            cur.execute(
                "SELECT c.id, c.id AS company_id, c.name AS firma, "
                "c.plz, c.city AS ort, c.address AS strasse, "
                "c.email, c.email AS company_email, c.website, c.about_url, "
                "c.services_url, c.ceo_name, c.ceo_gender, "
                "c.contact_form_found, c.contact_form_has_captcha, "
                "c.contact_form_action, c.phone, c.country, c.industry "
                "FROM companies c WHERE c.id = ANY(%s) ORDER BY c.id",
                (target,),
            )
            companies = []
            for row in cur.fetchall():
                d = dict(row)
                d['id'] = str(d['id'])
                d['company_id'] = str(d.get('company_id', d['id']))
                ceo_name = d.get('ceo_name') or ''
                parts = ceo_name.strip().split(' ', 1)
                d['ceo_first_name'] = parts[0] if len(parts) > 0 else ''
                d['ceo_last_name'] = parts[1] if len(parts) > 1 else ''
                companies.append(d)
            return companies
        except Exception as exc:
            logger.error(f"get_companies_by_ids failed: {exc}")
            try:
                self._db.connection.rollback()
            except Exception:
                pass
            return []

    def find_companies_by_domains(self, domains: list[str]) -> dict[str, int]:
        """Map each domain to an existing company ID, when one already exists.

        Discovery batches are small (X ≤ ~100), so instead of a normalising
        regexp scan over the whole ``companies`` table this expands every
        domain into its exact URL spellings and matches them against the
        indexed ``website`` / ``final_url`` columns.

        Args:
            domains: Registrable domains, lower-case, without scheme or ``www.``.

        Returns:
            ``{domain: company_id}`` for domains already present in the DB.
        """
        if self._db.conn is None or not domains:
            return {}

        variants: list[str] = []
        variant_to_domain: dict[str, str] = {}
        for domain in domains:
            for scheme in ("https://", "http://"):
                for host in (domain, f"www.{domain}"):
                    for suffix in ("", "/"):
                        url = f"{scheme}{host}{suffix}"
                        variants.append(url)
                        variant_to_domain[url] = domain

        cursor = self._db.connection.cursor()
        try:
            cursor.execute(
                "SELECT id, website, final_url FROM companies "
                "WHERE website = ANY(%s) OR final_url = ANY(%s) "
                "ORDER BY id",
                (variants, variants),
            )
            found: dict[str, int] = {}
            for company_id, website, final_url in cursor.fetchall():
                for value in (website, final_url):
                    domain = variant_to_domain.get(value or "")
                    # Keep the lowest ID per domain (rows come back ordered).
                    if domain and domain not in found:
                        found[domain] = int(company_id)
            return found
        except Exception as exc:
            logger.error(f"find_companies_by_domains failed: {exc}")
            try:
                self._db.connection.rollback()
            except Exception:
                pass
            return {}
        finally:
            cursor.close()
