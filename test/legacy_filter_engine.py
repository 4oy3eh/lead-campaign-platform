"""LEGACY reference copy of the set-based filter engine — TEST USE ONLY.

Frozen snapshot of database/filter_engine.py as of 2026-07-11, kept as the
behavioural reference for test_filter_engine_parity.py. The production engine
was rewritten on columnar numpy storage; this copy defines the expected
semantics. Do NOT import from production code and do NOT extend.

Original docstring follows.

Replaces the SQL-based CampaignFilterBuilder with a pure-Python pipeline.
Each rule is an independent class that returns ``frozenset[int]`` of excluded
company IDs. The engine computes counts and marginals by set arithmetic
— no additional SQL queries after the initial data load.

Typical usage::

    engine = FilterEngine()
    engine.load(db, campaign_type='email', profile_id='uuid-...')

    params = EngineParams.from_filter_widget(widget.get_filters(),
                                             campaign_type='email',
                                             profile_id='uuid-...')
    engine.recompute_all(params)

    total = engine.count()
    excluded_by_ceo = engine.marginal('require_ceo')
    included_ids = engine.get_included()   # pass to db.get_companies_by_ids()
"""
from __future__ import annotations

import functools
import logging
import re
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Optional, Protocol, runtime_checkable

from database.dedup_settings import DeduplicationSettings

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Data structures
# ---------------------------------------------------------------------------

@dataclass(slots=True)
class CompanyRecord:
    """Minimal company data needed for in-memory filter evaluation.

    Attributes:
        id: Primary key.
        email: Contact email address, empty string if absent.
        website: Company website, empty string if absent.
        ceo_name: CEO full name, empty string if absent/unavailable.
        ceo_gender: 'M', 'F', or empty string.
        country: ISO-2 country code, empty string if unknown.
        plz: Postal code, empty string if absent.
        city: City name, empty string if absent.
        industry: Industry string, empty string if absent.
        phone: Phone number, empty string if absent.
        address_key: Normalised plz+city+street prefix for address dedup.
        junk: True if junk_website flag is set.
        has_form_ready: True if company has a ready contact form.
    """

    id: int
    email: str
    website: str
    ceo_name: str
    ceo_gender: str
    country: str
    plz: str
    city: str
    industry: str
    industry_ai_category: str
    industry_ai_subcategory: str
    phone: str
    address_key: str
    source: str
    junk: bool
    has_form_ready: bool


@dataclass
class FilterContext:
    """All data loaded from DB needed to evaluate filter rules.

    Attributes:
        companies: All companies keyed by ID.
        all_ids: Frozen set of all company IDs (for fast set subtraction).
        sent_this: company_id -> latest sent_at for the active profile.
        sent_all: company_id -> latest sent_at across all profiles.
        excluded_elsewhere: IDs already excluded by every non-dedup rule, set
            by recompute_all before the dedup rules run. A dedup group's
            winner must be a row the other filters keep, or the whole group
            vanishes with it.
    """

    companies: dict[int, CompanyRecord]
    all_ids: frozenset[int]
    sent_this: dict[int, datetime]
    sent_all: dict[int, datetime]
    excluded_elsewhere: frozenset[int] = frozenset()


@dataclass
class EngineParams:
    """All parameters that control which companies are included in a campaign.

    Mirrors CampaignFilterParams but typed for the in-memory engine.

    Attributes:
        campaign_type: ``'email'`` or ``'forms'``.
        profile_id: Active profile UUID (used by per-profile rules).
        require_ceo: Only include companies with CEO name + gender.
        exclude_contacted_months: Per-profile sent-exclusion.
            None = disabled; 0 = exclude ever contacted; N = exclude last N months.
        exclude_contacted_any_months: Cross-profile sent-exclusion (same semantics).
        filter_countries: ISO-2 codes OR-ed; empty list = no filter.
        filter_plz_list: Exact 5-digit PLZ codes OR-ed; empty list = no filter.
        filter_city_tags: LIKE patterns OR-ed; empty list = no filter.
        filter_industry_tags: LIKE patterns OR-ed; empty list = no filter.
        dedup: Deduplication settings; None = all dedup rules disabled.
    """

    campaign_type: str = 'email'
    profile_id: str = ''
    require_ceo: bool = True
    exclude_contacted_months: Optional[int] = 0
    exclude_contacted_any_months: Optional[int] = None
    filter_countries: list[str] = field(default_factory=list)
    filter_plz_list: list[str] = field(default_factory=list)
    filter_city_tags: list[str] = field(default_factory=list)
    filter_industry_tags: list[str] = field(default_factory=list)
    filter_industry_exclude_tags: list[str] = field(default_factory=list)
    filter_industry_ai_category_tags: list[str] = field(default_factory=list)
    filter_industry_ai_subcategory_tags: list[str] = field(default_factory=list)
    filter_source_tags: list[str] = field(default_factory=list)
    dedup: Optional[DeduplicationSettings] = None
    reserved_ids: frozenset[int] = field(default_factory=frozenset)

    @classmethod
    def from_filter_widget(
        cls,
        filters: dict,
        campaign_type: str,
        profile_id: str,
    ) -> "EngineParams":
        """Build EngineParams from CampaignFilterWidget.get_filters() dict.

        Args:
            filters: Dict returned by ``get_filters()``.
            campaign_type: ``'email'`` or ``'forms'``.
            profile_id: Active profile UUID.

        Returns:
            New EngineParams instance.
        """
        return cls(
            campaign_type=campaign_type,
            profile_id=profile_id,
            require_ceo=filters.get("require_ceo", True),
            exclude_contacted_months=filters.get("exclude_contacted_months", 0),
            exclude_contacted_any_months=filters.get("exclude_contacted_any_months"),
            filter_countries=filters.get("filter_countries") or [],
            filter_plz_list=filters.get("filter_plz_list") or [],
            filter_city_tags=filters.get("filter_city_tags") or [],
            filter_industry_tags=filters.get("filter_industry_tags") or [],
            filter_industry_exclude_tags=filters.get("filter_industry_exclude_tags") or [],
            filter_industry_ai_category_tags=filters.get("filter_industry_ai_category_tags") or [],
            filter_industry_ai_subcategory_tags=filters.get("filter_industry_ai_subcategory_tags") or [],
            filter_source_tags=filters.get("filter_source_tags") or [],
            dedup=filters.get("dedup"),
        )


# ---------------------------------------------------------------------------
# Helper utilities
# ---------------------------------------------------------------------------

def _like_to_regex(pattern: str) -> re.Pattern[str]:
    """Compile a SQL LIKE pattern to a cached regex.

    Args:
        pattern: SQL LIKE pattern, e.g. ``%Berlin%``.

    Returns:
        Compiled case-insensitive regex pattern.
    """
    regex = ''.join(
        '.*' if ch == '%' else '.' if ch == '_' else re.escape(ch)
        for ch in pattern
    )
    return re.compile(regex, re.IGNORECASE)


@functools.lru_cache(maxsize=256)
def _compiled_like(pattern: str) -> re.Pattern[str]:
    """Return a compiled, LRU-cached regex for *pattern*.

    Args:
        pattern: SQL LIKE pattern string.

    Returns:
        Compiled regex, reused across calls with the same pattern.
    """
    return _like_to_regex(pattern)


def _is_plz_wildcard(s: str) -> bool:
    """Return True if *s* is a PLZ LIKE pattern (contains ``_`` or ``%``)."""
    return "_" in s or "%" in s


def _like_match(value: str, pattern: str) -> bool:
    """Return True if *value* matches the SQL LIKE *pattern* (case-insensitive).

    ``%`` matches any sequence of characters; ``_`` matches any single character.
    The compiled regex is cached via ``_compiled_like`` so repeated calls with
    the same pattern do not recompile.

    Args:
        value: String to test.
        pattern: SQL LIKE pattern, e.g. ``%Berlin%``.

    Returns:
        True if value matches the pattern.
    """
    if not value:
        return False
    return bool(_compiled_like(pattern).fullmatch(value))


def _cutoff(months: Optional[int] = None, weeks: Optional[int] = None) -> datetime:
    """Return the cutoff datetime for a time-based exclusion rule.

    Args:
        months: Number of months back from now; 0 means "ever" (returns min datetime).
        weeks: Number of weeks back from now; 0 means "ever".

    Returns:
        Cutoff datetime; anything sent on or after this date is excluded.
    """
    if months is not None:
        return datetime.min if months == 0 else datetime.now() - timedelta(days=months * 30)
    if weeks is not None:
        return datetime.min if weeks == 0 else datetime.now() - timedelta(weeks=weeks)
    return datetime.min


# ---------------------------------------------------------------------------
# Filter rules
# ---------------------------------------------------------------------------

@runtime_checkable
class FilterRule(Protocol):
    """Protocol for a single filter rule.

    Each rule independently computes a set of company IDs that it excludes.
    Rules are stateless — all inputs come via ``ctx`` and ``params``.
    """

    name: str

    def compute(self, ctx: FilterContext, params: EngineParams) -> frozenset[int]:
        """Return the set of company IDs excluded by this rule.

        Args:
            ctx: Loaded company and sent-history data.
            params: Current filter parameters.

        Returns:
            Frozen set of excluded company IDs.
        """
        ...


class BaseEmailRule:
    """Exclude companies ineligible for an email campaign.

    Excludes companies without an email address, without a website, or with
    junk_website set. Always active for ``campaign_type == 'email'``.
    """

    name = 'base_email'

    def compute(self, ctx: FilterContext, params: EngineParams) -> frozenset[int]:
        return frozenset(
            cid for cid, c in ctx.companies.items()
            if not c.email or not c.website or c.junk
        )


class BaseFormsRule:
    """Exclude companies ineligible for a contact-form campaign.

    Excludes companies without a ready contact form or with junk_website set.
    Always active for ``campaign_type == 'forms'``.
    """

    name = 'base_forms'

    def compute(self, ctx: FilterContext, params: EngineParams) -> frozenset[int]:
        return frozenset(
            cid for cid, c in ctx.companies.items()
            if not c.has_form_ready or c.junk
        )


class RequireCEORule:
    """Exclude companies without a validated CEO name and non-null gender.

    Matches the original SQL: ceo_name IS NOT NULL AND ceo_name != 'unavailable'
    AND ceo_gender IS NOT NULL. Active when ``params.require_ceo`` is True.
    """

    name = 'require_ceo'

    def compute(self, ctx: FilterContext, params: EngineParams) -> frozenset[int]:
        if not params.require_ceo:
            return frozenset()
        unavailable = {'unavailable', 'unbekannt', 'unknown', ''}
        return frozenset(
            cid for cid, c in ctx.companies.items()
            if not c.ceo_name
            or c.ceo_name.lower().strip() in unavailable
            or not c.ceo_gender
        )


class SkipThisProfileRule:
    """Exclude companies already contacted via the active profile within N months.

    Uses sent history from the current profile only (``ctx.sent_this``).
    Active when ``params.exclude_contacted_months`` is not None.
    """

    name = 'skip_this'

    def compute(self, ctx: FilterContext, params: EngineParams) -> frozenset[int]:
        if params.exclude_contacted_months is None:
            return frozenset()
        cutoff = _cutoff(months=params.exclude_contacted_months)
        return frozenset(
            cid for cid, sent_at in ctx.sent_this.items()
            if sent_at >= cutoff
        )


class SkipAnyProfileRule:
    """Exclude companies already contacted via ANY profile within N months.

    Uses cross-profile sent history (``ctx.sent_all``).
    Active when ``params.exclude_contacted_any_months`` is not None.
    """

    name = 'skip_any'

    def compute(self, ctx: FilterContext, params: EngineParams) -> frozenset[int]:
        if params.exclude_contacted_any_months is None:
            return frozenset()
        cutoff = _cutoff(months=params.exclude_contacted_any_months)
        return frozenset(
            cid for cid, sent_at in ctx.sent_all.items()
            if sent_at >= cutoff
        )


class GeoRule:
    """Exclude companies that do not match any active geographic/industry filter.

    Each filter type (country, PLZ, city, industry) is OR-ed internally.
    Multiple active types are AND-ed. Empty lists mean "no filter for this type".
    Active when at least one geo/industry filter is non-empty.
    """

    name = 'geo'

    def compute(self, ctx: FilterContext, params: EngineParams) -> frozenset[int]:
        countries = params.filter_countries
        plz_list = params.filter_plz_list
        city_tags = params.filter_city_tags
        industry_tags = params.filter_industry_tags
        ai_cat_tags = params.filter_industry_ai_category_tags
        ai_subcat_tags = params.filter_industry_ai_subcategory_tags
        source_tags = params.filter_source_tags

        if not any([countries, plz_list, city_tags, industry_tags, ai_cat_tags, ai_subcat_tags, source_tags]):
            return frozenset()

        plz_exact = frozenset(p for p in plz_list if not _is_plz_wildcard(p))
        plz_patterns = [p for p in plz_list if _is_plz_wildcard(p)]

        excluded: set[int] = set()
        for cid, c in ctx.companies.items():
            if countries and c.country.upper() not in countries:
                excluded.add(cid)
                continue
            if plz_list and c.plz not in plz_exact and not any(_like_match(c.plz, p) for p in plz_patterns):
                excluded.add(cid)
                continue
            if city_tags and not any(_like_match(c.city, t) for t in city_tags):
                excluded.add(cid)
                continue
            if industry_tags and not any(_like_match(c.industry, t) for t in industry_tags):
                excluded.add(cid)
                continue
            if ai_cat_tags and not any(_like_match(c.industry_ai_category, t) for t in ai_cat_tags):
                excluded.add(cid)
                continue
            if ai_subcat_tags and not any(_like_match(c.industry_ai_subcategory, t) for t in ai_subcat_tags):
                excluded.add(cid)
                continue
            if source_tags and not any(_like_match(c.source, t) for t in source_tags):
                excluded.add(cid)
        return frozenset(excluded)


class IndustryExcludeRule:
    """Exclude companies whose industry matches any of the exclusion patterns.

    Uses the same LIKE-pattern matching as GeoRule's industry include filter,
    but inverts the logic: matching companies are excluded instead of kept.
    Active when ``params.filter_industry_exclude_tags`` is non-empty.
    """

    name = 'industry_exclude'

    def compute(self, ctx: FilterContext, params: EngineParams) -> frozenset[int]:
        tags = params.filter_industry_exclude_tags
        if not tags:
            return frozenset()
        return frozenset(
            cid for cid, c in ctx.companies.items()
            if c.industry and any(_like_match(c.industry, t) for t in tags)
        )


#: Dedup rules read ctx.excluded_elsewhere, so they run after the others.
_CONTEXT_DEPENDENT_RULES: frozenset[str] = frozenset({
    'same_website', 'same_email', 'same_ceo', 'same_phone', 'same_address',
})


def _dedup_key(ctx: "FilterContext", base=None):
    """Return a min() key ranking rows the other filters keep ahead of the rest.

    Mirrors ``database.filter_engine._dedup_priority``.
    """
    blocked = ctx.excluded_elsewhere
    if base is None:
        return lambda cid: (1 if cid in blocked else 0, cid)
    return lambda cid: (1 if cid in blocked else 0, base(cid), cid)


class SameWebsiteDedup:
    """Keep only the best representative company per unique website.

    Groups ALL companies that share the same website URL, regardless of email,
    form, or junk status — those conditions are handled by BaseEmailRule /
    BaseFormsRule / other rules. Within each group, the representative is chosen
    by campaign-type priority so that the most useful record survives:

    - email campaigns: prefer companies with a non-empty email; break ties by
      lowest ID.
    - forms campaigns: prefer companies with ``has_form_ready``; break ties by
      lowest ID.

    Companies without a website are never touched by this rule.
    Active when ``params.dedup.same_website`` is True.
    """

    name = 'same_website'

    def compute(self, ctx: FilterContext, params: EngineParams) -> frozenset[int]:
        if params.dedup is None or not params.dedup.same_website:
            return frozenset()

        # Group ALL companies by website — no pre-eligibility filter here.
        by_website: dict[str, list[int]] = defaultdict(list)
        for cid, c in ctx.companies.items():
            if c.website:
                by_website[c.website].append(cid)

        excluded: set[int] = set()
        for ids in by_website.values():
            if len(ids) <= 1:
                continue

            # Pick the best representative for this website group.
            if params.campaign_type == 'email':
                # Prefer companies that have an email address; then lowest ID.
                base = lambda cid: 0 if ctx.companies[cid].email else 1  # noqa: E731
            else:
                # Prefer companies with a ready contact form; then lowest ID.
                base = lambda cid: 0 if ctx.companies[cid].has_form_ready else 1  # noqa: E731

            winner = min(ids, key=_dedup_key(ctx, base))
            excluded.update(cid for cid in ids if cid != winner)

        return frozenset(excluded)


class SameEmailDedup:
    """Exclude duplicate email addresses within the load and from sent history.

    Two-pass deduplication:
    1. Raw dedup — within all loaded companies, keep only the lowest-ID company
       per unique email address.  Prevents sending to the same address twice in
       a single campaign run even with no prior history.
    2. History dedup — additionally exclude companies whose email was contacted
       across any profile within ``same_email_months`` months (0 = ever).

    Companies without an email are never touched by this rule.

    Active when ``params.dedup.same_email_months`` is not None.
    """

    name = 'same_email'

    def compute(self, ctx: FilterContext, params: EngineParams) -> frozenset[int]:
        if params.dedup is None or params.dedup.same_email_months is None:
            return frozenset()

        excluded: set[int] = set()

        # Pass 1 — raw dedup: keep lowest-ID company per unique email.
        by_email: dict[str, list[int]] = defaultdict(list)
        for cid, c in ctx.companies.items():
            if c.email:
                by_email[c.email.lower()].append(cid)

        for ids in by_email.values():
            if len(ids) > 1:
                winner = min(ids, key=_dedup_key(ctx))
                excluded.update(cid for cid in ids if cid != winner)

        # Pass 2 — history dedup: exclude emails contacted recently (any profile).
        cutoff = _cutoff(months=params.dedup.same_email_months)
        contacted_emails: set[str] = set()
        for cid, sent_at in ctx.sent_all.items():
            if sent_at >= cutoff:
                c = ctx.companies.get(cid)
                if c and c.email:
                    contacted_emails.add(c.email.lower())

        for cid, c in ctx.companies.items():
            if c.email and c.email.lower() in contacted_emails:
                excluded.add(cid)

        return frozenset(excluded)


class SameCEODedup:
    """Exclude duplicate CEO names within the load and from sent history.

    Two-pass deduplication:
    1. Raw dedup — within all loaded companies, keep only the lowest-ID company
       per unique CEO name.  This prevents sending to the same person multiple
       times in a single campaign, even with a fresh database.
    2. History dedup — additionally exclude companies whose CEO was already
       contacted via the active profile within ``same_ceo_months`` months
       (0 = ever contacted).

    Companies without a CEO name or with placeholder values
    ('unavailable', 'unbekannt', 'unknown') are never touched by this rule.

    Active when ``params.dedup.same_ceo_months`` is not None.
    """

    name = 'same_ceo'

    _UNAVAILABLE = frozenset({'unavailable', 'unbekannt', 'unknown', ''})

    def compute(self, ctx: FilterContext, params: EngineParams) -> frozenset[int]:
        if params.dedup is None or params.dedup.same_ceo_months is None:
            return frozenset()

        excluded: set[int] = set()

        # Pass 1 — raw dedup: keep lowest-ID company per unique CEO name.
        by_ceo: dict[str, list[int]] = defaultdict(list)
        for cid, c in ctx.companies.items():
            name = (c.ceo_name or '').lower().strip()
            if name and name not in self._UNAVAILABLE:
                by_ceo[name].append(cid)

        for ids in by_ceo.values():
            if len(ids) > 1:
                winner = min(ids, key=_dedup_key(ctx))
                excluded.update(cid for cid in ids if cid != winner)

        # Pass 2 — history dedup: exclude CEOs already contacted this profile.
        cutoff = _cutoff(months=params.dedup.same_ceo_months)
        contacted_ceos: set[str] = set()
        for cid, sent_at in ctx.sent_this.items():
            if sent_at >= cutoff:
                c = ctx.companies.get(cid)
                if c and c.ceo_name:
                    contacted_ceos.add(c.ceo_name.lower().strip())

        for cid, c in ctx.companies.items():
            name = (c.ceo_name or '').lower().strip()
            if name and name not in self._UNAVAILABLE and name in contacted_ceos:
                excluded.add(cid)

        return frozenset(excluded)


class SamePhoneDedup:
    """Exclude duplicate phone numbers within the load and from sent history.

    Two-pass deduplication:
    1. Raw dedup — within all loaded companies, keep only the lowest-ID company
       per unique phone number.  Prevents sending to the same number twice in
       a single campaign run even with no prior history.
    2. History dedup — additionally exclude companies whose phone was ever
       contacted across any profile.

    Companies without a phone number are never touched by this rule.
    Active when ``params.dedup.same_phone`` is True.
    """

    name = 'same_phone'

    def compute(self, ctx: FilterContext, params: EngineParams) -> frozenset[int]:
        if params.dedup is None or not params.dedup.same_phone:
            return frozenset()

        excluded: set[int] = set()

        # Pass 1 — raw dedup: keep lowest-ID company per unique phone number.
        by_phone: dict[str, list[int]] = defaultdict(list)
        for cid, c in ctx.companies.items():
            if c.phone:
                by_phone[c.phone].append(cid)

        for ids in by_phone.values():
            if len(ids) > 1:
                winner = min(ids, key=_dedup_key(ctx))
                excluded.update(cid for cid in ids if cid != winner)

        # Pass 2 — history dedup: exclude phones ever contacted (any profile).
        contacted_phones: set[str] = set()
        for cid in ctx.sent_all:
            c = ctx.companies.get(cid)
            if c and c.phone:
                contacted_phones.add(c.phone)

        for cid, c in ctx.companies.items():
            if c.phone and c.phone in contacted_phones:
                excluded.add(cid)

        return frozenset(excluded)


class SameAddressDedup:
    """Exclude companies that share a physical address within the load and from history.

    Two-pass deduplication:
    1. Raw dedup — within all loaded companies, group by normalised address and
       keep only the lowest-ID company per group.  A match requires the same
       normalised street prefix AND at least one of: same PLZ or same city.
       Two matching keys are built per company:
         - ``address_norm + "|" + plz``
         - ``address_norm + "|" + city_norm``
       If any key collides between two companies, they are considered duplicates.

    2. History dedup — additionally exclude companies whose address was contacted
       across any profile within ``same_address_weeks`` weeks (0 = ever).
       Uses the same two-key scheme against the sent-history address keys.

    Companies with no address string are never touched by this rule.

    Active when ``params.dedup.same_address_weeks`` is not None.
    """

    name = 'same_address'

    @staticmethod
    def _address_keys(c: CompanyRecord) -> list[str]:
        """Return the 1–2 match keys for company *c*.

        Returns an empty list when the address string is absent, so companies
        without address data are silently skipped.
        """
        addr = (c.address_key or '').split('|')[2] if c.address_key else ''
        addr = addr.strip()
        if not addr:
            return []
        keys: list[str] = []
        if c.plz:
            keys.append(f"{addr}|{c.plz}")
        if c.city:
            keys.append(f"{addr}|{c.city.lower()[:20]}")
        return keys

    def compute(self, ctx: FilterContext, params: EngineParams) -> frozenset[int]:
        if params.dedup is None or params.dedup.same_address_weeks is None:
            return frozenset()

        excluded: set[int] = set()

        # Pre-compute keys once per company — reused in both passes.
        cid_keys: dict[int, list[str]] = {
            cid: self._address_keys(c)
            for cid, c in ctx.companies.items()
        }

        # Pass 1 — raw dedup: group companies by address keys, keep lowest ID.
        key_to_ids: dict[str, list[int]] = defaultdict(list)
        for cid, keys in cid_keys.items():
            for key in keys:
                key_to_ids[key].append(cid)

        for ids in key_to_ids.values():
            if len(ids) > 1:
                winner = min(ids, key=_dedup_key(ctx))
                excluded.update(cid for cid in ids if cid != winner)

        # Pass 2 — history dedup: exclude addresses contacted recently (any profile).
        cutoff = _cutoff(weeks=params.dedup.same_address_weeks)
        contacted_keys: set[str] = set()
        for cid, sent_at in ctx.sent_all.items():
            if sent_at >= cutoff:
                c = ctx.companies.get(cid)
                if c:
                    contacted_keys.update(self._address_keys(c))

        for cid, keys in cid_keys.items():
            if any(k in contacted_keys for k in keys):
                excluded.add(cid)

        return frozenset(excluded)


class ReservedIDsRule:
    """Exclude companies reserved by any pending scheduled campaign."""

    name = 'reserved_ids'

    def compute(self, ctx: FilterContext, params: EngineParams) -> frozenset[int]:
        return frozenset(params.reserved_ids) if params.reserved_ids else frozenset()


# ---------------------------------------------------------------------------
# Filter engine
# ---------------------------------------------------------------------------

_ALL_RULES: list[FilterRule] = [
    BaseEmailRule(),
    BaseFormsRule(),
    RequireCEORule(),
    SkipThisProfileRule(),
    SkipAnyProfileRule(),
    GeoRule(),
    IndustryExcludeRule(),
    SameWebsiteDedup(),
    SameEmailDedup(),
    SameCEODedup(),
    SamePhoneDedup(),
    SameAddressDedup(),
    ReservedIDsRule(),
]

_RULE_MAP: dict[str, FilterRule] = {r.name: r for r in _ALL_RULES}


def _rule_params_hash(name: str, params: EngineParams) -> int:
    """Return a hash of exactly the EngineParams fields that affect *name*'s output.

    Used by FilterEngine to skip recomputing a rule when only unrelated
    params changed (e.g. PLZ edit → only 'geo' is rehashed, dedup rules
    get a cache hit and are skipped entirely).

    Args:
        name: Rule name string, e.g. ``'geo'`` or ``'same_email'``.
        params: Current filter parameters.

    Returns:
        An integer hash that changes iff the rule's inputs changed.
    """
    d = params.dedup
    key: tuple
    if name in ('base_email', 'base_forms'):
        key = ()
    elif name == 'require_ceo':
        key = (params.require_ceo,)
    elif name == 'skip_this':
        key = (params.exclude_contacted_months,)
    elif name == 'skip_any':
        key = (params.exclude_contacted_any_months,)
    elif name == 'geo':
        key = (
            tuple(sorted(params.filter_countries)),
            tuple(sorted(params.filter_plz_list)),
            tuple(sorted(params.filter_city_tags)),
            tuple(sorted(params.filter_industry_tags)),
            tuple(sorted(params.filter_industry_ai_category_tags)),
            tuple(sorted(params.filter_industry_ai_subcategory_tags)),
            tuple(sorted(params.filter_source_tags)),
        )
    elif name == 'industry_exclude':
        key = (tuple(sorted(params.filter_industry_exclude_tags)),)
    elif name == 'same_website':
        key = (d.same_website if d else False, params.campaign_type)
    elif name == 'same_email':
        key = (d.same_email_months if d else None,)
    elif name == 'same_ceo':
        key = (d.same_ceo_months if d else None,)
    elif name == 'same_phone':
        key = (d.same_phone if d else False,)
    elif name == 'same_address':
        key = (d.same_address_weeks if d else None,)
    elif name == 'reserved_ids':
        key = (tuple(sorted(params.reserved_ids)) if params.reserved_ids else (),)
    else:
        key = (name,)
    return hash(key)


def _active_rule_names(params: EngineParams) -> list[str]:
    """Return ordered list of rule names that are active for *params*.

    Args:
        params: Current engine parameters.

    Returns:
        List of rule name strings that should contribute to exclusion.
    """
    names: list[str] = []
    if params.campaign_type == 'email':
        names.append('base_email')
    else:
        names.append('base_forms')

    if params.require_ceo:
        names.append('require_ceo')
    if params.exclude_contacted_months is not None:
        names.append('skip_this')
    if params.exclude_contacted_any_months is not None:
        names.append('skip_any')
    if any([params.filter_countries, params.filter_plz_list,
            params.filter_city_tags, params.filter_industry_tags,
            params.filter_industry_ai_category_tags,
            params.filter_industry_ai_subcategory_tags,
            params.filter_source_tags]):
        names.append('geo')
    if params.filter_industry_exclude_tags:
        names.append('industry_exclude')

    if params.dedup:
        if params.dedup.same_website:
            names.append('same_website')
        if params.dedup.same_email_months is not None:
            names.append('same_email')
        if params.dedup.same_ceo_months is not None:
            names.append('same_ceo')
        if params.dedup.same_phone:
            names.append('same_phone')
        if params.dedup.same_address_weeks is not None:
            names.append('same_address')

    if params.reserved_ids:
        names.append('reserved_ids')

    return names


class FilterEngine:
    """In-memory campaign filter engine.

    Loads company and sent-history data once from the DB, then evaluates all
    filter rules in memory. Counts and marginal contributions are computed by
    pure set arithmetic — no further DB queries.

    Usage::

        engine = FilterEngine()
        engine.load(db, 'email', profile_uuid)
        engine.recompute_all(params)

        total = engine.count()
        ceo_marginal = engine.marginal('require_ceo')
        ids = engine.get_included()  # pass to db.get_companies_by_ids()
    """

    def __init__(self, data_cache: Optional[object] = None) -> None:
        self._ctx: Optional[FilterContext] = None
        self._cache: dict[str, frozenset[int]] = {}
        self._hash_cache: dict[str, int] = {}  # rule_name → hash of its last params
        self._active: list[str] = []
        self._loaded: bool = False
        # Optional AppDataCache: when present, load()/reload_sent_history()
        # route through it instead of hitting the DB directly. Cache misses
        # still trigger a DB load, so behaviour is identical when data is
        # stale — only the hit path is faster.
        self._data_cache = data_cache

    def set_data_cache(self, data_cache: Optional[object]) -> None:
        """Attach or detach an AppDataCache. Safe to call anytime."""
        self._data_cache = data_cache

    @property
    def is_loaded(self) -> bool:
        """True if company data has been loaded from the DB."""
        return self._loaded

    @property
    def total_companies(self) -> int:
        """Total number of companies in the loaded dataset (unfiltered)."""
        if self._ctx is None:
            return 0
        return len(self._ctx.all_ids)

    def load(self, db: object, profile_id: str) -> None:
        """Load company data and sent history from *db* into memory.

        After loading, call ``recompute_all(params)`` to evaluate rules.
        Safe to call again on profile switch or DB reconnect.

        Args:
            db: DB manager with ``load_filter_data()``, ``load_sent_history()``,
                and ``load_sent_history_all_profiles()`` methods.
            profile_id: Active profile UUID.
        """
        try:
            if self._data_cache is not None:
                companies = self._data_cache.get_companies(db)
                sent_this = self._data_cache.get_sent_history(db, profile_id)
                sent_all = self._data_cache.get_sent_history_all_profiles(db)
            else:
                companies = db.load_filter_data()  # type: ignore[attr-defined]
                sent_this = db.load_sent_history(profile_id)  # type: ignore[attr-defined]
                sent_all = db.load_sent_history_all_profiles()  # type: ignore[attr-defined]
            self._ctx = FilterContext(
                companies=companies,
                all_ids=frozenset(companies.keys()),
                sent_this=sent_this,
                sent_all=sent_all,
            )
            self._cache = {}
            self._hash_cache = {}
            self._active = []
            self._loaded = True
            logger.info(
                f"FilterEngine loaded: {len(companies)} companies, "
                f"{len(sent_this)} this-profile sent, {len(sent_all)} all-profile sent"
            )
        except Exception as exc:
            logger.error(f"FilterEngine.load failed: {exc}")
            self._loaded = False

    def reload_sent_history(self, db: object, profile_id: str) -> None:
        """Refresh only the sent-history data without reloading all companies.

        Call after a sending campaign completes to pick up new exclusions.

        Args:
            db: DB manager (same as passed to ``load()``).
            profile_id: Active profile UUID.
        """
        if self._ctx is None:
            return
        try:
            if self._data_cache is not None:
                self._ctx.sent_this = self._data_cache.get_sent_history(db, profile_id)
                self._ctx.sent_all = self._data_cache.get_sent_history_all_profiles(db)
            else:
                self._ctx.sent_this = db.load_sent_history(profile_id)  # type: ignore[attr-defined]
                self._ctx.sent_all = db.load_sent_history_all_profiles()  # type: ignore[attr-defined]
            self._cache = {}       # data changed → all rule results are stale
            self._hash_cache = {}  # invalidate; caller should recompute_all()
            logger.debug("FilterEngine: sent history reloaded")
        except Exception as exc:
            logger.error(f"FilterEngine.reload_sent_history failed: {exc}")

    def recompute_all(self, params: EngineParams) -> None:
        """Evaluate all filter rules for *params* and cache results.

        This is the hot path — called on every filter change. Typically <100 ms
        for 50k companies on a modern desktop. Call ``count()`` and ``marginal()``
        after this to read results.

        Args:
            params: Current filter parameters from the UI.
        """
        if self._ctx is None:
            logger.debug("FilterEngine.recompute_all called before load()")
            return

        self._active = _active_rule_names(params)
        skipped = 0

        # Two phases, mirroring the columnar engine: dedup rules choose their
        # surviving representative among rows the other rules keep, so they
        # need those results first.
        deferred = [n for n in self._active if n in _CONTEXT_DEPENDENT_RULES]
        ordered = [n for n in self._active if n not in _CONTEXT_DEPENDENT_RULES]

        for phase, names in ((0, ordered), (1, deferred)):
            if phase == 1:
                if not names:
                    break
                self._ctx.excluded_elsewhere = self._union_excluded(ordered)
                # The deferred results depend on that union too, so the cache
                # key must move with it.
                self._cache = {k: v for k, v in self._cache.items()
                               if k not in _CONTEXT_DEPENDENT_RULES}
                self._hash_cache = {k: v for k, v in self._hash_cache.items()
                                    if k not in _CONTEXT_DEPENDENT_RULES}
            for name in names:
                rule = _RULE_MAP.get(name)
                if rule is None:
                    continue
                h = _rule_params_hash(name, params)
                if self._hash_cache.get(name) == h and name in self._cache:
                    skipped += 1
                    continue  # params unchanged — reuse cached result
                try:
                    self._cache[name] = rule.compute(self._ctx, params)
                    self._hash_cache[name] = h
                except Exception as exc:
                    logger.error(f"FilterRule '{name}' compute failed: {exc}")
                    self._cache[name] = frozenset()
        if skipped:
            logger.debug("recompute_all: %d/%d rules skipped (cache hit)", skipped, len(self._active))

    def _union_excluded(self, rule_names: list[str]) -> frozenset[int]:
        """Return the union of cached excluded sets for the given rules.

        Args:
            rule_names: Names of rules to combine.

        Returns:
            Frozen set of all excluded company IDs.
        """
        result: set[int] = set()
        for name in rule_names:
            result |= self._cache.get(name, frozenset())
        return frozenset(result)

    def count(self) -> int:
        """Return the number of companies that pass all active filters.

        Returns:
            Integer count; 0 if no data loaded.
        """
        if self._ctx is None:
            return 0
        return len(self._ctx.all_ids - self._union_excluded(self._active))

    def marginal(self, rule_name: str) -> int:
        """Return how many extra companies are excluded solely by *rule_name*.

        Avoids double-counting: the result shows companies this rule excludes
        ABOVE what the other active rules already exclude.

        Args:
            rule_name: Name of the rule to measure (must be currently active).

        Returns:
            Non-negative integer; 0 if rule is not active or not cached.
        """
        if self._ctx is None or rule_name not in self._active:
            return 0
        rule_set = self._cache.get(rule_name, frozenset())
        others = [n for n in self._active if n != rule_name]
        other_excluded = self._union_excluded(others)
        return len(rule_set - other_excluded)

    def raw_excluded(self, rule_name: str) -> int | None:
        """Return how many companies this rule excludes independently of other rules.

        Unlike ``marginal()``, this count is not adjusted for overlap with
        other active rules. Use it to show per-rule impact in the UI.

        Args:
            rule_name: Name of the rule to query.

        Returns:
            Count of excluded companies, or ``None`` if the rule is not active.
        """
        if self._ctx is None or rule_name not in self._active:
            return None
        return len(self._cache.get(rule_name, frozenset()))

    def count_matching_plz(self, plz_list: list[str]) -> int:
        """Count distinct PLZ codes in loaded data that match *plz_list*.

        Used to show how many real postal codes a wildcard pattern covers.
        Both exact codes and LIKE patterns (``_``, ``%``) are supported.

        Args:
            plz_list: Normalised PLZ entries (``*`` already converted to ``_``).

        Returns:
            Number of distinct PLZ values present in the dataset that match.
        """
        if self._ctx is None or not plz_list:
            return 0
        plz_exact = frozenset(p for p in plz_list if not _is_plz_wildcard(p))
        plz_patterns = [p for p in plz_list if _is_plz_wildcard(p)]
        matched: set[str] = set()
        for c in self._ctx.companies.values():
            if not c.plz:
                continue
            if c.plz in plz_exact or any(_like_match(c.plz, p) for p in plz_patterns):
                matched.add(c.plz)
        return len(matched)

    def get_included(self) -> list[int]:
        """Return sorted list of company IDs that pass all active filters.

        Pass this to ``db.get_companies_by_ids()`` to fetch full company data.

        Returns:
            Sorted list of included company IDs.
        """
        if self._ctx is None:
            return []
        included = self._ctx.all_ids - self._union_excluded(self._active)
        return sorted(included)
