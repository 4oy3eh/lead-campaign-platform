"""SQL building blocks shared by the queries in ``database/``.

Pure functions, no connection: the geographic and industry WHERE conditions
of the SQL loaders (:class:`CampaignFilter`, :func:`plz_conditions`), the
column clamp and UPDATE builder of the AI enrichment write
(:func:`clip_col`, :func:`unified_enrichment_update`), the one-followup-per-firm rule
(:func:`latest_mail_condition`) and the company field
normaliser the senders rely on (:func:`normalize_company_fields`).
"""

from __future__ import annotations

from typing import Tuple


# Hard column-width caps for the narrow VARCHAR columns the AI enrichers write.
# The model can emit an over-long plz / ceo_gender / form_method; without this
# clamp a single such value raised "value too long for type character
# varying(10)" and aborted the entire night-batch collect. Truncating is a
# safety net — semantic normalisation lives in enrichment/result_mapping.py.
COMPANIES_COL_MAXLEN = {"plz": 10, "ceo_gender": 10, "city": 100, "country": 100}


def clip_col(col: str, value):
    """Truncate *value* to the DB width of *col* (no-op for wide/unknown cols)."""
    maxlen = COMPANIES_COL_MAXLEN.get(col)
    if maxlen is not None and isinstance(value, str) and len(value) > maxlen:
        return value[:maxlen]
    return value


def is_test_address(column: str) -> str:
    """SQL condition: *column* is a test address saved with a test campaign.

    Args:
        column: The SQL expression holding the recipient address.
    """
    return f"""EXISTS (
        SELECT 1 FROM scheduled_campaigns test
        WHERE test.is_test = 1 AND POSITION(
            '"test_email": "' || LOWER({column}) || '"'
            IN LOWER(test.campaign_settings)) > 0)"""


def latest_mail_condition(table: str) -> str:
    """SQL condition: the firm got no mail after the row ``es``.

    A firm mailed in two campaigns has two rows at ``sent_1``, but gets one
    followup, to the newer mail. ``sent_at`` becomes the time of the followup when
    it is sent, so it also closes the older row; a first mail sent after that is
    due a followup again. Failed mails do not count, nor do open ones without a
    Message-ID, because no followup can answer them.

    Nor does an open mail to neither the firm's address nor the row's own: it may be
    a test mail. Once it got a followup it does count, so a firm whose address changed
    gets one in total; only the test addresses saved with the campaigns are excluded.

    Args:
        table: The ``emails_sent`` table, aliased ``es`` in the query, with
            ``companies`` as ``c``.
    """
    return f"""NOT EXISTS (
        SELECT 1 FROM {table} later
        WHERE later.company_id = es.company_id
          AND later.status IS DISTINCT FROM 'failed'
          AND (later.status IS DISTINCT FROM 'sent_1' OR later.smtp_message_id IS NOT NULL)
          AND (COALESCE(later.sent_at, '-infinity'), later.id)
            > (COALESCE(es.sent_at, '-infinity'), es.id)
          AND (LOWER(later.recipient_email) IN (LOWER(es.recipient_email), LOWER(c.email))
               OR (later.followup_message_id IS NOT NULL
                   AND NOT {is_test_address("later.recipient_email")}))
    )"""


#: Order of the rows due a followup: oldest first. Of a firm's several rows the one
#: at its current address comes first, then the newest; its followup closes the rest.
FOLLOWUP_ORDER = """MIN(es.sent_at) OVER (PARTITION BY c.id), c.id,
    (LOWER(es.recipient_email) = LOWER(c.email)) IS TRUE DESC, es.sent_at DESC, es.id DESC"""


def unified_enrichment_update(
    website: str, data: dict, overwrite_contacts: bool = False
) -> tuple[str, list] | None:
    """Build the UPDATE of ``update_company_unified_enrichment``.

    Args:
        website: Exact website URL the UPDATE targets.
        data: The enrichment fields (see that method).
        overwrite_contacts: Contacts overwrite instead of filling gaps.

    Returns:
        ``(sql, params)``, or None when *data* has nothing to write.
    """
    # AI-owned fields — AI result wins over previous AI result
    overwrite_fields = {
        "industry_ai_category", "industry_ai_subcategory",
        "impressum_url",
    }
    # Contact fields — fill-if-empty unless overwrite_contacts
    contact_fields = {"ceo_name", "ceo_gender", "email"}
    # Fill-if-empty fields — don't clobber existing OSM / manually entered data
    coalesce_fields = {"address", "plz", "city", "country"}

    overwrite = {
        k: clip_col(k, v) for k, v in data.items()
        if k in overwrite_fields and v is not None
    }
    contacts = {
        k: clip_col(k, v) for k, v in data.items()
        if k in contact_fields and v is not None
    }
    coalesce = {
        k: clip_col(k, v) for k, v in data.items()
        if k in coalesce_fields and v is not None
    }
    if overwrite_contacts:
        overwrite.update(contacts)
        contacts = {}

    if not overwrite and not contacts and not coalesce:
        return None

    parts = []
    params: list = []
    for k, v in overwrite.items():
        parts.append(f"{k} = %s")
        params.append(v)
    for k, v in contacts.items():
        if k == "ceo_name":
            # 'unavailable' is the legacy "nothing found" marker — treat as empty
            parts.append(
                "ceo_name = COALESCE(NULLIF(NULLIF(ceo_name, ''), 'unavailable'), %s)"
            )
            params.append(v)
        elif k == "ceo_gender":
            # Follows ceo_name: only written when the (old) ceo_name was empty,
            # so name and gender always describe the same person.
            parts.append(
                "ceo_gender = CASE WHEN ceo_name IS NULL OR ceo_name = '' "
                "OR ceo_name = 'unavailable' THEN %s ELSE ceo_gender END"
            )
            params.append(v)
        elif k == "email":
            # The email here is the impressum address (current/authoritative).
            # For OSM-sourced rows the stored email may be stale, so override
            # it; other sources keep fill-if-empty so curated / other-scraper
            # emails survive. A NULL source falls through to fill-if-empty.
            parts.append(
                "email = CASE WHEN LOWER(source) = 'osm' THEN %s "
                "ELSE COALESCE(NULLIF(email, ''), %s) END"
            )
            params.append(v)
            params.append(v)
        else:
            parts.append(f"{k} = COALESCE(NULLIF({k}, ''), %s)")
            params.append(v)
    for k, v in coalesce.items():
        parts.append(f"{k} = COALESCE(NULLIF({k}, ''), %s)")
        params.append(v)

    params.append(website)
    return f"UPDATE companies SET {', '.join(parts)} WHERE website = %s", params


# ============================================================================
# SQL FILTER HELPERS
# ============================================================================

class CampaignFilter:
    """Geographic and industry WHERE conditions for the SQL loaders.

    Campaign selection itself runs in memory (``filter_engine``).
    """

    @staticmethod
    def geo_filters(
        countries: list[str] | None = None,
        plz_list: list[str] | None = None,
        city_tags: list[str] | None = None,
        industry_tags: list[str] | None = None,
        source_tags: list[str] | None = None,
    ) -> Tuple[str, list]:
        """Return (conditions_string, params) for geographic and industry filters.

        All filters are optional — None or empty list means no filter.
        Tags are LIKE patterns: wildcards like '%Berlin%' or exact like 'München'.
        Multiple tags in one group are OR-ed.

        Args:
            countries: ISO country codes, e.g. ['DE', 'AT', 'CH'].
            plz_list: Exact PLZ values ('10115') and/or LIKE patterns with
                '%'/'_' wildcards ('1%', '10___'), mixed freely.
            city_tags: LIKE patterns for city (OR-ed).
            industry_tags: LIKE patterns for industry (OR-ed).
            source_tags: Exact source values (OR-ed), e.g. ['verbaende.com', 'osm'].
        """
        conditions: list[str] = []
        params: list = []
        if countries:
            placeholders = ",".join(["%s"] * len(countries))
            conditions.append(f"c.country IN ({placeholders})")
            params.extend(c.upper() for c in countries)
        if plz_list:
            sub, plz_params = plz_conditions(plz_list, "c.plz", "%s")
            conditions.append(sub)
            params.extend(plz_params)
        if city_tags:
            sub = " OR ".join("LOWER(c.city) LIKE LOWER(%s)" for _ in city_tags)
            conditions.append(f"({sub})")
            params.extend(city_tags)
        if industry_tags:
            sub = " OR ".join("LOWER(c.industry) LIKE LOWER(%s)" for _ in industry_tags)
            conditions.append(f"({sub})")
            params.extend(industry_tags)
        if source_tags:
            sub = " OR ".join("LOWER(c.source) LIKE LOWER(%s)" for _ in source_tags)
            conditions.append(f"({sub})")
            params.extend(source_tags)
        return (" AND ".join(conditions), params) if conditions else ("", [])

    @staticmethod
    def geo_filters_scalar(
        country: str = "",
        plz_prefix: str = "",
        city: str = "",
    ) -> Tuple[str, list]:
        """:meth:`geo_filters` for the single-value form the enrichment loaders use.

        The loaders below take one country code, one PLZ prefix and one city
        substring; :meth:`geo_filters` takes lists. Handing it the strings
        directly made Python iterate them character by character, which is why
        every geographic filter in enrichment silently matched nothing:
        ``country="DE"`` built ``c.country IN ('D','E')`` and ``city="Berlin"``
        built six single-letter patterns. Written once here so the call sites
        cannot drift apart again.

        Args:
            country: ISO country code, e.g. ``"DE"``. Empty means no filter.
            plz_prefix: PLZ starts-with value, e.g. ``"10"`` for 10000-10999.
            city: City substring; matched case-insensitively at both ends.

        Returns:
            ``(conditions_string, params)``, exactly as :meth:`geo_filters`.
        """
        return CampaignFilter.geo_filters(
            countries=[country] if country else None,
            plz_list=[f"{plz_prefix}%"] if plz_prefix else None,
            city_tags=[f"%{city}%"] if city else None,
        )


def plz_conditions(
    plz_list: list[str], column: str, placeholder: str
) -> Tuple[str, list]:
    """Build an OR-group for PLZ values that may mix exact codes and patterns.

    Values containing ``%`` or ``_`` are treated as SQL LIKE patterns (the UI
    converts ``*`` to ``_`` in ``_parse_plz``); plain values use a fast IN().

    Args:
        plz_list: Mixed exact PLZ codes and LIKE patterns.
        column: Qualified column name, e.g. ``"c.plz"``.
        placeholder: DB-API placeholder, ``"%s"`` for psycopg2.

    Returns:
        Tuple ``("(…OR…)", params)``.
    """
    exact = [p for p in plz_list if "%" not in p and "_" not in p]
    patterns = [p for p in plz_list if "%" in p or "_" in p]
    parts: list[str] = []
    params: list = []
    if exact:
        placeholders = ",".join([placeholder] * len(exact))
        parts.append(f"{column} IN ({placeholders})")
        params.extend(exact)
    for pattern in patterns:
        parts.append(f"{column} LIKE {placeholder}")
        params.append(pattern)
    return "(" + " OR ".join(parts) + ")", params


# ============================================================================
# FIELD NORMALIZER
# ============================================================================

def normalize_company_fields(company: dict) -> None:
    """
    Normalize a company dict so workers and templates see consistent field names.

    ceo_name  → ceo_last_name (last word), nachname (same), vorname (rest)
    ceo_gender → anrede  (Herr / Frau)
    titel      → '' if not present
    """
    ceo_full = (company.get('ceo_name') or '').strip()
    if ceo_full:
        parts = ceo_full.split()
        last  = parts[-1]
        first = ' '.join(parts[:-1]) if len(parts) > 1 else ''
    else:
        last  = ''
        first = ''

    company.setdefault('ceo_last_name', last)
    company.setdefault('nachname',      last)
    company.setdefault('vorname',       first)
    company.setdefault('anrede',        company.get('ceo_gender', ''))
    company.setdefault('titel',         '')
