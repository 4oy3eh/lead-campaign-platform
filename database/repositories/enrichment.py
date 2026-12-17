"""Enrichment and validation: which companies a pipeline works on, and its writes.

The validators (country, junk website, CEO name) and the enrichment modes
(industry, CEO, e-mail, the unified pass) read their input here, one row per
company or per unique website, and write their results back to
``companies``. Most writes go by website, so every company sharing a site
gets the same result.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from typing import TYPE_CHECKING, Dict, List, Optional

from psycopg2.extras import RealDictCursor

from database.sql_filters import CampaignFilter, plz_conditions, unified_enrichment_update

if TYPE_CHECKING:
    from database.connection import Database

logger = logging.getLogger(__name__)


class EnrichmentRepository:
    """Inputs and results of the validators and enrichers (``db.enrichment``)."""

    def __init__(self, db: Database) -> None:
        """Bind to a database.

        Args:
            db: The connection owner; ``db.connection`` is read on every call.
        """
        self._db = db

    def get_companies_for_validation(self, limit: int) -> List[Dict]:
        """
        Companies not yet validated (country IS NULL) and not excluded.
        Used by enrichment/run_validators.py CLI.
        limit=0 means no limit (all companies).
        """
        cursor = self._db.connection.cursor(cursor_factory=RealDictCursor)
        if limit > 0:
            cursor.execute("""
                SELECT id, name, website, address, city, plz, phone, country
                FROM companies
                WHERE (country IS NULL OR country = '')
                ORDER BY id
                LIMIT %s
            """, (limit,))
        else:
            cursor.execute("""
                SELECT id, name, website, address, city, plz, phone, country
                FROM companies
                WHERE (country IS NULL OR country = '')
                ORDER BY id
            """)
        results = cursor.fetchall()
        cursor.close()
        logger.info(f"Loaded {len(results)} companies for validation")
        return [dict(row) for row in results]

    def set_company_junk_website(self, company_id: int) -> None:
        """Flag a company's website as a junk/aggregator domain."""
        cursor = self._db.connection.cursor()
        cursor.execute(
            "UPDATE companies SET junk_website = TRUE WHERE id = %s",
            (company_id,),
        )
        self._db.connection.commit()
        cursor.close()
        logger.debug(f"Marked company {company_id} as junk website")

    def set_company_country(self, company_id: int, country: str) -> None:
        """Set ISO 3166-1 alpha-2 country code for a company."""
        cursor = self._db.connection.cursor()
        cursor.execute("""
            UPDATE companies SET country = %s WHERE id = %s
        """, (country, company_id))
        self._db.connection.commit()
        cursor.close()
        logger.debug(f"Set country={country} for company {company_id}")

    def get_companies_for_enrichment_validation(
        self,
        filter_countries: list[str] | None = None,
        overwrite: bool = False,
    ) -> List[Dict]:
        """Return companies for the validator pipeline.

        Args:
            filter_countries: ISO country codes to filter by. None = all countries.
            overwrite: When False, skip companies already marked as junk_website=TRUE.
                When True, include all so the junk_website flag can be corrected.

        Returns:
            List of company dicts including the junk_website field.
        """
        conditions: list[str] = []
        params: list = []

        if not overwrite:
            # PG stores junk_website as BOOLEAN
            conditions.append("(c.junk_website IS NULL OR c.junk_website = FALSE)")

        if filter_countries:
            placeholders = ",".join(["%s"] * len(filter_countries))
            conditions.append(f"c.country IN ({placeholders})")
            params.extend(c.upper() for c in filter_countries)

        where = ("WHERE " + " AND ".join(conditions)) if conditions else ""

        cursor = self._db.connection.cursor(cursor_factory=RealDictCursor)
        try:
            cursor.execute(
                f"SELECT MIN(c.id) as id, MIN(c.name) as name, c.website, "
                f"MIN(c.address) as address, MIN(c.city) as city, MIN(c.plz) as plz, "
                f"MIN(c.country) as country, MIN(c.phone) as phone, "
                f"BOOL_OR(c.junk_website) as junk_website "
                f"FROM companies c {where} GROUP BY c.website ORDER BY MIN(c.id)",
                params,
            )
            results = cursor.fetchall()
        except Exception as exc:
            logger.error(f"get_companies_for_enrichment_validation failed: {exc}")
            try:
                self._db.connection.rollback()
            except Exception:
                pass
            return []
        finally:
            cursor.close()

        logger.info(f"Loaded {len(results)} unique websites for enrichment validation")
        return [dict(row) for row in results]

    def get_companies_for_ceo_validation(
        self,
        limit: int = 0,
        country: str = "",
        plz_prefix: str = "",
        city: str = "",
        filter_plz_list: list[str] | None = None,
    ) -> List[Dict]:
        """Companies with an existing CEO name suitable for Gemini validation.

        Args:
            limit: Max rows (0 = all).
            country: ISO country code filter.
            plz_prefix: PLZ starts-with filter.
            city: City substring filter.
        """
        conditions = [
            "c.ceo_name IS NOT NULL",
            "c.ceo_name != ''",
            "c.ceo_name != 'unavailable'",
        ]
        params: list = []

        geo_cond, geo_params = CampaignFilter.geo_filters_scalar(country, plz_prefix, city)
        if geo_cond:
            conditions.append(geo_cond)
            params.extend(geo_params)

        if filter_plz_list:
            sub, plz_params = plz_conditions(filter_plz_list, "c.plz", "%s")
            conditions.append(sub)
            params.extend(plz_params)

        where = "WHERE " + " AND ".join(conditions)
        limit_clause = f"LIMIT {limit}" if limit > 0 else ""

        cursor = self._db.connection.cursor(cursor_factory=RealDictCursor)
        try:
            cursor.execute(
                f"SELECT c.id, c.ceo_name, c.ceo_gender "
                f"FROM companies c {where} ORDER BY c.id {limit_clause}",
                params,
            )
            results = cursor.fetchall()
        finally:
            cursor.close()

        logger.info(f"Loaded {len(results)} companies for CEO validation")
        return [dict(row) for row in results]

    def get_companies_for_ceo_extraction(
        self,
        limit: int = 0,
        country: str = "",
        plz_prefix: str = "",
        city: str = "",
        filter_plz_list: list[str] | None = None,
    ) -> List[Dict]:
        """Companies without a CEO name but with an impressum_url for Gemini extraction.

        Args:
            limit: Max rows (0 = all).
            country: ISO country code filter.
            plz_prefix: PLZ starts-with filter.
            city: City substring filter.
        """
        conditions = [
            "(c.ceo_name IS NULL OR c.ceo_name = '' OR c.ceo_name = 'unavailable')",
            "c.impressum_url IS NOT NULL",
            "c.impressum_url != ''",
        ]
        params: list = []

        geo_cond, geo_params = CampaignFilter.geo_filters_scalar(country, plz_prefix, city)
        if geo_cond:
            conditions.append(geo_cond)
            params.extend(geo_params)

        if filter_plz_list:
            sub, plz_params = plz_conditions(filter_plz_list, "c.plz", "%s")
            conditions.append(sub)
            params.extend(plz_params)

        where = "WHERE " + " AND ".join(conditions)
        limit_clause = f"LIMIT {limit}" if limit > 0 else ""

        cursor = self._db.connection.cursor(cursor_factory=RealDictCursor)
        try:
            cursor.execute(
                f"SELECT c.id, c.impressum_url "
                f"FROM companies c {where} ORDER BY c.id {limit_clause}",
                params,
            )
            results = cursor.fetchall()
        finally:
            cursor.close()

        logger.info(f"Loaded {len(results)} companies for CEO extraction")
        return [dict(row) for row in results]

    def update_company_ceo(
        self,
        company_id: int,
        ceo_name: Optional[str],
        ceo_gender: Optional[str],
    ) -> None:
        """Update CEO name and gender for a single company.

        Args:
            company_id: Primary key of the company.
            ceo_name: Validated/extracted CEO name, or None to clear.
            ceo_gender: 'Herr' | 'Frau' | None.
        """
        cursor = self._db.connection.cursor()
        try:
            cursor.execute(
                "UPDATE companies SET ceo_name = %s, ceo_gender = %s WHERE id = %s",
                (ceo_name, ceo_gender, company_id),
            )
            self._db.connection.commit()
        finally:
            cursor.close()
        logger.debug(f"Updated CEO for company {company_id}: {ceo_name} ({ceo_gender})")

    def get_companies_for_industry_enrichment(
        self,
        limit: int = 0,
        country: str = "",
        plz_prefix: str = "",
        city: str = "",
        overwrite: bool = False,
        filter_industry_tags: list[str] | None = None,
        filter_source_tags: list[str] | None = None,
        filter_plz_list: list[str] | None = None,
    ) -> List[Dict]:
        """Companies with a website that need industry classification — one row per unique website.

        Deduplicates by website so each domain is fetched and analysed only once.
        Results are propagated to all companies sharing the same website via
        ``update_industry_by_website``.

        Args:
            limit: Max rows (0 = all).
            country: ISO country code filter.
            plz_prefix: PLZ starts-with filter.
            city: City substring filter.
            overwrite: If True, include companies that already have a category.
            filter_industry_tags: LIKE patterns for industry, OR-ed (e.g. ['%test%']).
        """
        conditions = [
            "c.website IS NOT NULL",
            "c.website != ''",
        ]
        if not overwrite:
            conditions.append(
                "(c.industry_ai_category IS NULL OR c.industry_ai_category = '')"
            )
        params: list = []

        geo_cond, geo_params = CampaignFilter.geo_filters_scalar(country, plz_prefix, city)
        if geo_cond:
            conditions.append(geo_cond)
            params.extend(geo_params)

        if filter_industry_tags:
            sub = " OR ".join("LOWER(c.industry) LIKE LOWER(%s)" for _ in filter_industry_tags)
            conditions.append(f"({sub})")
            params.extend(filter_industry_tags)

        if filter_source_tags:
            sub = " OR ".join("LOWER(c.source) LIKE LOWER(%s)" for _ in filter_source_tags)
            conditions.append(f"({sub})")
            params.extend(filter_source_tags)

        if filter_plz_list:
            sub, plz_params = plz_conditions(filter_plz_list, "c.plz", "%s")
            conditions.append(sub)
            params.extend(plz_params)

        where = "WHERE " + " AND ".join(conditions)
        limit_clause = f"LIMIT {limit}" if limit > 0 else ""

        cursor = self._db.connection.cursor(cursor_factory=RealDictCursor)
        try:
            cursor.execute(
                f"SELECT MIN(c.id) AS id, MIN(c.name) AS name, c.website "
                f"FROM companies c {where} GROUP BY c.website ORDER BY MIN(c.id) {limit_clause}",
                params,
            )
            results = cursor.fetchall()
        finally:
            cursor.close()

        logger.info(f"Loaded {len(results)} unique websites for industry enrichment")
        return [dict(row) for row in results]

    def get_companies_for_ceo_finding(
        self,
        limit: int = 0,
        country: str = "",
        plz_prefix: str = "",
        city: str = "",
        overwrite: bool = False,
        filter_industry_tags: list[str] | None = None,
        filter_source_tags: list[str] | None = None,
        filter_plz_list: list[str] | None = None,
    ) -> List[Dict]:
        """Companies with a website but no CEO name — one row per unique website.

        Deduplicates by website so each domain is processed only once.
        Results are propagated to all companies sharing the same website via
        ``update_ceo_by_website``.

        Args:
            limit: Max rows (0 = all).
            country: ISO country code filter.
            plz_prefix: PLZ starts-with filter.
            city: City substring filter.
            overwrite: If True, include companies that already have a ceo_name.
            filter_industry_tags: LIKE patterns for industry, OR-ed (e.g. ['%test%']).
        """
        conditions = [
            "c.website IS NOT NULL",
            "c.website != ''",
            "c.junk_website = FALSE",
        ]
        if not overwrite:
            conditions.append(
                "(c.ceo_name IS NULL OR c.ceo_name = '' OR c.ceo_name = 'unavailable')"
            )
        params: list = []

        geo_cond, geo_params = CampaignFilter.geo_filters_scalar(country, plz_prefix, city)
        if geo_cond:
            conditions.append(geo_cond)
            params.extend(geo_params)

        if filter_industry_tags:
            sub = " OR ".join("LOWER(c.industry) LIKE LOWER(%s)" for _ in filter_industry_tags)
            conditions.append(f"({sub})")
            params.extend(filter_industry_tags)

        if filter_source_tags:
            sub = " OR ".join("LOWER(c.source) LIKE LOWER(%s)" for _ in filter_source_tags)
            conditions.append(f"({sub})")
            params.extend(filter_source_tags)

        if filter_plz_list:
            sub, plz_params = plz_conditions(filter_plz_list, "c.plz", "%s")
            conditions.append(sub)
            params.extend(plz_params)

        where = "WHERE " + " AND ".join(conditions)
        limit_clause = f"LIMIT {limit}" if limit > 0 else ""

        cursor = self._db.connection.cursor(cursor_factory=RealDictCursor)
        try:
            cursor.execute(
                f"SELECT MIN(c.id) AS id, MIN(c.name) AS name, c.website "
                f"FROM companies c {where} GROUP BY c.website ORDER BY MIN(c.id) {limit_clause}",
                params,
            )
            results = cursor.fetchall()
        finally:
            cursor.close()

        logger.info(f"Loaded {len(results)} unique websites for CEO finding")
        return [dict(row) for row in results]

    def get_companies_for_email_finding(
        self,
        limit: int = 0,
        country: str = "",
        plz_prefix: str = "",
        city: str = "",
        overwrite: bool = False,
        filter_industry_tags: list[str] | None = None,
        filter_source_tags: list[str] | None = None,
        filter_plz_list: list[str] | None = None,
    ) -> List[Dict]:
        """Companies with a website but no email — one row per unique website.

        Deduplicates by website so each domain is fetched only once.
        Results are propagated to all companies sharing the same website via
        ``update_email_by_website``.

        Args:
            limit: Max rows (0 = all).
            country: ISO country code filter.
            plz_prefix: PLZ starts-with filter.
            city: City substring filter.
            overwrite: If True, include companies that already have an email.
            filter_industry_tags: LIKE patterns for industry, OR-ed (e.g. ['%test%']).
        """
        conditions = [
            "c.website IS NOT NULL",
            "c.website != ''",
            "c.junk_website = FALSE",
        ]
        if not overwrite:
            conditions.append("(c.email IS NULL OR c.email = '')")
        params: list = []

        geo_cond, geo_params = CampaignFilter.geo_filters_scalar(country, plz_prefix, city)
        if geo_cond:
            conditions.append(geo_cond)
            params.extend(geo_params)

        if filter_industry_tags:
            sub = " OR ".join("LOWER(c.industry) LIKE LOWER(%s)" for _ in filter_industry_tags)
            conditions.append(f"({sub})")
            params.extend(filter_industry_tags)

        if filter_source_tags:
            sub = " OR ".join("LOWER(c.source) LIKE LOWER(%s)" for _ in filter_source_tags)
            conditions.append(f"({sub})")
            params.extend(filter_source_tags)

        if filter_plz_list:
            sub, plz_params = plz_conditions(filter_plz_list, "c.plz", "%s")
            conditions.append(sub)
            params.extend(plz_params)

        where = "WHERE " + " AND ".join(conditions)
        limit_clause = f"LIMIT {limit}" if limit > 0 else ""

        cursor = self._db.connection.cursor(cursor_factory=RealDictCursor)
        try:
            cursor.execute(
                f"SELECT MIN(c.id) AS id, MIN(c.name) AS name, c.website "
                f"FROM companies c {where} GROUP BY c.website ORDER BY MIN(c.id) {limit_clause}",
                params,
            )
            results = cursor.fetchall()
        finally:
            cursor.close()

        logger.info(f"Loaded {len(results)} unique websites for email finding")
        return [dict(row) for row in results]

    # ------------------------------------------------------------------
    # BULK-BY-WEBSITE WRITE METHODS
    # ------------------------------------------------------------------

    def update_ceo_by_website(
        self,
        website: str,
        ceo_name: Optional[str],
        ceo_gender: Optional[str],
    ) -> int:
        """Update ceo_name and ceo_gender for all companies with the given website.

        Args:
            website: Exact website URL to match.
            ceo_name: CEO full name, or None to clear.
            ceo_gender: 'Herr' | 'Frau' | None.

        Returns:
            Number of company rows updated.
        """
        cursor = self._db.connection.cursor()
        try:
            cursor.execute(
                "UPDATE companies SET ceo_name = %s, ceo_gender = %s WHERE website = %s",
                (ceo_name, ceo_gender, website),
            )
            count = cursor.rowcount
            self._db.connection.commit()
        finally:
            cursor.close()
        logger.debug(f"Updated CEO for {count} companies with website={website}: {ceo_name}")
        return count

    def update_email_by_website(self, website: str, email: str) -> int:
        """Update email for all companies with the given website.

        Args:
            website: Exact website URL to match.
            email: Email address to store.

        Returns:
            Number of company rows updated.
        """
        cursor = self._db.connection.cursor()
        try:
            cursor.execute(
                "UPDATE companies SET email = %s WHERE website = %s",
                (email, website),
            )
            count = cursor.rowcount
            self._db.connection.commit()
        finally:
            cursor.close()
        logger.debug(f"Updated email for {count} companies with website={website}: {email}")
        return count

    def update_industry_by_website(
        self, website: str, category: str, subcategory: str
    ) -> int:
        """Update industry fields for all companies with the given website.

        Args:
            website: Exact website URL to match.
            category: Main industry category (in German).
            subcategory: Industry subcategory / specialisation (in German).

        Returns:
            Number of company rows updated.
        """
        cursor = self._db.connection.cursor()
        try:
            cursor.execute(
                "UPDATE companies SET industry_ai_category = %s, industry_ai_subcategory = %s "
                "WHERE website = %s",
                (category, subcategory, website),
            )
            count = cursor.rowcount
            self._db.connection.commit()
        finally:
            cursor.close()
        logger.debug(
            f"Updated industry for {count} companies with website={website}: {category}"
        )
        return count

    def set_junk_website_by_website(self, website: str) -> int:
        """Flag all companies with the given website as junk.

        Args:
            website: Exact website URL to match.

        Returns:
            Number of company rows updated.
        """
        cursor = self._db.connection.cursor()
        try:
            cursor.execute(
                "UPDATE companies SET junk_website = TRUE WHERE website = %s",
                (website,),
            )
            count = cursor.rowcount
            self._db.connection.commit()
        finally:
            cursor.close()
        logger.debug(f"Marked {count} companies as junk for website={website}")
        return count

    def reset_junk_website_by_website(self, website: str) -> int:
        """Clear junk_website flag for all companies with the given website.

        Args:
            website: Exact website URL to match.

        Returns:
            Number of company rows updated.
        """
        cursor = self._db.connection.cursor()
        try:
            cursor.execute(
                "UPDATE companies SET junk_website = FALSE WHERE website = %s",
                (website,),
            )
            count = cursor.rowcount
            self._db.connection.commit()
        finally:
            cursor.close()
        logger.debug(f"Reset junk_website for {count} companies with website={website}")
        return count

    def get_companies_for_unified_enrichment(
        self,
        limit: int = 0,
        filter_countries: list[str] | None = None,
        filter_industry_tags: list[str] | None = None,
        filter_source_tags: list[str] | None = None,
        filter_plz_list: list[str] | None = None,
        filter_ids: list[int] | None = None,
        overwrite: bool = False,
        recheck_days: int = 0,
    ) -> list[dict]:
        """Companies missing industry, CEO name, or email — one row per unique website.

        Args:
            limit: Max rows (0 = all).
            filter_countries: LIKE patterns for country, OR-ed (e.g. ['DE', 'AT']).
            filter_industry_tags: LIKE patterns for industry, OR-ed (e.g. ['%test%']).
            filter_source_tags: LIKE patterns for source, OR-ed.
            filter_plz_list: Exact/prefix PLZ patterns, OR-ed.
            filter_ids: Restrict to these company IDs. Used by the discovery
                module to enrich exactly the batch it just imported, instead
                of everything sharing its source tag.
            overwrite: If True, include companies that already have all three fields.
            recheck_days: Skip companies already checked within the last N days
                (unified_checked_at) — avoids re-paying for sites where the
                missing data simply does not exist. 0 = no cooldown.
                Ignored when overwrite=True.

        Returns:
            List of dicts with keys: id, name, plz, website.
        """
        if filter_ids is not None and not filter_ids:
            return []
        conditions = [
            "c.website IS NOT NULL",
            "c.website != ''",
            "(c.junk_website IS NULL OR c.junk_website = FALSE)",
            # Skip websites whose redirect destination is already a known website in DB.
            # This handles the case where two DB entries resolve to the same server.
            "NOT EXISTS (SELECT 1 FROM companies c2 WHERE c2.final_url = c.website AND c2.final_url IS NOT NULL)",
        ]
        params: list = []

        if not overwrite:
            conditions.append(
                "("
                "(c.industry_ai_category IS NULL OR c.industry_ai_category = '') "
                "OR (c.ceo_name IS NULL OR c.ceo_name = '' OR c.ceo_name = 'unavailable') "
                "OR (c.email IS NULL OR c.email = '')"
                ")"
            )
            if recheck_days and recheck_days > 0:
                conditions.append(
                    "(c.unified_checked_at IS NULL "
                    "OR c.unified_checked_at < NOW() - make_interval(days => %s))"
                )
                params.append(int(recheck_days))

        if filter_countries:
            sub = " OR ".join("LOWER(c.country) LIKE LOWER(%s)" for _ in filter_countries)
            conditions.append(f"({sub})")
            params.extend(filter_countries)

        if filter_industry_tags:
            sub = " OR ".join("LOWER(c.industry) LIKE LOWER(%s)" for _ in filter_industry_tags)
            conditions.append(f"({sub})")
            params.extend(filter_industry_tags)

        if filter_source_tags:
            sub = " OR ".join("LOWER(c.source) LIKE LOWER(%s)" for _ in filter_source_tags)
            conditions.append(f"({sub})")
            params.extend(filter_source_tags)

        if filter_plz_list:
            sub, plz_params = plz_conditions(filter_plz_list, "c.plz", "%s")
            conditions.append(sub)
            params.extend(plz_params)

        if filter_ids:
            conditions.append("c.id = ANY(%s)")
            params.append([int(i) for i in filter_ids])

        where = "WHERE " + " AND ".join(conditions)
        limit_clause = f"LIMIT {limit}" if limit > 0 else ""

        cursor = self._db.connection.cursor(cursor_factory=RealDictCursor)
        try:
            cursor.execute(
                f"SELECT MIN(c.id) AS id, MIN(c.name) AS name, MIN(c.plz) AS plz, c.website "
                f"FROM companies c {where} GROUP BY c.website ORDER BY MIN(c.id) {limit_clause}",
                params,
            )
            results = cursor.fetchall()
        finally:
            cursor.close()

        logger.info(f"Loaded {len(results)} unique websites for unified enrichment")
        return [dict(row) for row in results]

    def mark_unified_checked(self, website: str) -> int:
        """Stamp unified_checked_at = now on all companies sharing *website*.

        Called after the unified enricher processed a website (whether or not
        anything was found) so re-runs can skip it for ``recheck_days``.

        Args:
            website: Exact website URL used as lookup key.

        Returns:
            Number of company rows updated.
        """
        cursor = self._db.connection.cursor()
        try:
            cursor.execute(
                "UPDATE companies SET unified_checked_at = NOW() WHERE website = %s",
                (website,),
            )
            count = cursor.rowcount
            self._db.connection.commit()
        finally:
            cursor.close()
        return count

    def save_company_final_url(self, website: str, final_url: str) -> int:
        """Store the post-redirect URL for all companies with the given website.

        Args:
            website: Original website value used as lookup key.
            final_url: Actual URL after all HTTP redirects.

        Returns:
            Number of rows updated.
        """
        cursor = self._db.connection.cursor()
        try:
            cursor.execute(
                "UPDATE companies SET final_url = %s WHERE website = %s",
                (final_url, website),
            )
            count = cursor.rowcount
            self._db.connection.commit()
        except Exception:
            self._db.connection.rollback()
            raise
        finally:
            cursor.close()
        logger.debug(f"Saved final_url={final_url} for website={website} ({count} rows)")
        return count

    def update_company_unified_enrichment(
        self, website: str, data: dict, overwrite_contacts: bool = False
    ) -> int:
        """Update all companies sharing a website with unified enrichment results.

        Only fields present and non-None in *data* are written — existing values
        for other fields are preserved.  AI-owned fields (industry_ai_*,
        impressum_url) always overwrite.  CEO fields (ceo_name, ceo_gender) fill
        only empty values by default.  The email is treated as the current,
        authoritative impressum value: for OSM-sourced companies (source='osm')
        it overrides the stored email — OSM addresses are often stale while the
        impressum is up to date — but for every other source it fills only when
        empty, so curated or other-scraper emails are never clobbered.  Address
        fields (address, plz, city, country) use COALESCE so they never
        overwrite already-populated values (e.g. from OSM import).

        Args:
            website: Exact website URL; all companies.website = website are updated.
            data: Dict with any subset of keys:
                industry_ai_category, industry_ai_subcategory,
                ceo_name, ceo_gender, email, impressum_url,
                address, plz, city, country.
            overwrite_contacts: When True (re-validation run), email/ceo_name/
                ceo_gender overwrite existing values instead of filling gaps.

        Returns:
            Number of company rows updated.
        """
        statement = unified_enrichment_update(website, data, overwrite_contacts)
        if statement is None:
            return 0
        cursor = self._db.connection.cursor()
        try:
            cursor.execute(*statement)
            count = cursor.rowcount
            self._db.connection.commit()
        except Exception:
            self._db.connection.rollback()
            raise
        finally:
            cursor.close()

        logger.debug(
            f"Unified enrichment: updated {count} companies for website={website}, "
            f"fields={sorted(data)}"
        )
        return count

    def update_companies_unified_enrichment(
        self, items: Sequence[tuple[str, dict]]
    ) -> int:
        """Apply :meth:`update_company_unified_enrichment` to many websites at once.

        Same fill rules (fill-gaps mode), one transaction and one commit for
        all of *items*, so a million websites are not a million commits. On
        an error nothing of the batch is written.

        Args:
            items: ``(website, data)`` pairs, *data* as for
                :meth:`update_company_unified_enrichment`.

        Returns:
            Number of company rows updated.
        """
        statements = [statement for website, data in items
                      if (statement := unified_enrichment_update(website, data))]
        if not statements:
            return 0
        count = 0
        cursor = self._db.connection.cursor()
        try:
            for statement in statements:
                cursor.execute(*statement)
                count += cursor.rowcount
            self._db.connection.commit()
        except Exception:
            self._db.connection.rollback()
            raise
        finally:
            cursor.close()
        return count
