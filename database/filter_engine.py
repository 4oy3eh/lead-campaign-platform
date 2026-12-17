"""In-memory campaign filter engine (columnar, numpy-backed).

Each rule is an independent class that returns a boolean numpy mask of
EXCLUDED rows over the loaded :class:`~database.columnar_store.CompanyColumnStore`.
The engine computes counts and per-rule marginals with vectorised mask
arithmetic — no additional SQL queries after the initial data load.

This is the columnar rewrite of the original set-based engine (2026-07).
The public API is unchanged (``load`` / ``recompute_all`` / ``count`` /
``marginal`` / ``raw_excluded`` / ``get_included`` / ``count_matching_plz``);
only the internal representation moved from ``dict[int, CompanyRecord]`` +
``frozenset[int]`` to dictionary-encoded numpy columns + bool masks. The
behavioural reference lives in ``test/legacy_filter_engine.py`` and parity
is enforced by ``test/test_filter_engine_parity.py``.

Why columnar: at 1.2M companies the record-dict cost ~700 MB and each rule
pass iterated millions of Python objects. Columns cost ~100 bytes/company
and rules run as vectorised numpy ops, which keeps the live filter-count
UI instant up to ~10M companies. LIKE patterns are evaluated against the
unique values of a column (thousands), never against every row (millions).

Typical usage::

    engine = FilterEngine()
    engine.load(db, profile_id='uuid-...')

    params = EngineParams.from_filter_widget(widget.get_filters(),
                                             campaign_type='email',
                                             profile_id='uuid-...')
    engine.recompute_all(params)

    total = engine.count()
    excluded_by_ceo = engine.marginal('require_ceo')
    included_ids = engine.get_included()   # pass to db.companies.get_companies_by_ids()
"""
from __future__ import annotations

import functools
import logging
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Iterable, Optional, Protocol, runtime_checkable

import numpy as np

from database.columnar_store import (
    CompanyColumnStore,
    build_store_from_db,
    dt_to_epoch,
)
from database.dedup_settings import DeduplicationSettings
from database.wz.code_store import WZAligned, WZCodeStore, WZNodeIndex

if TYPE_CHECKING:
    from database.app_data_cache import AppDataCache
    from database.connection import Database

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Data structures
# ---------------------------------------------------------------------------

@dataclass(slots=True)
class CompanyRecord:
    """Minimal company data for filter evaluation (legacy load path).

    Still produced by ``db.filter_data.load_filter_data()``; the engine
    converts records into a columnar store on load. New code should prefer
    the streaming ``load_filter_data_columnar()`` path which skips this
    object entirely.

    Attributes:
        id: Primary key.
        name: Company name, empty string if absent. Used only to derive the
            organisation dedup key; never rendered from here.
        email: Contact email address, empty string if absent.
        website: Company website, empty string if absent.
        ceo_name: CEO full name, empty string if absent/unavailable.
        ceo_gender: 'M', 'F', or empty string.
        country: ISO-2 country code, empty string if unknown.
        plz: Postal code, empty string if absent.
        city: City name, empty string if absent.
        industry: Industry string, empty string if absent.
        industry_ai_category: Legacy AI category; no rule reads it (campaigns
            filter by WZ codes). Kept because ``load_filter_data()``
            still builds records with it.
        industry_ai_subcategory: Legacy, as ``industry_ai_category``.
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
    name: str = ""


@dataclass
class FilterContext:
    """All loaded data needed to evaluate filter rules.

    Attributes:
        store: Columnar company snapshot.
        sent_this: company_id -> latest sent_at for the active profile.
        sent_all: company_id -> latest sent_at across all profiles.
        sent_this_ts: Per-row epoch seconds for ``sent_this`` (NaN = never).
        sent_all_ts: Per-row epoch seconds for ``sent_all`` (NaN = never).
        excluded_elsewhere: Rows already excluded by every OTHER active rule,
            set by :meth:`FilterEngine.recompute_all` before the organisation
            dedup rule runs. ``None`` when not yet computed.

            Why it exists: a dedup rule groups over the whole dataset, so its
            winner can be a row that another filter then drops — and the entire
            group disappears. Measured on live data, one Verband family's winner was
            an ``osm`` row removed by a ``source`` filter, taking all 19
            ``verbaende.com`` rows with it. Sorting already-excluded rows last
            makes the surviving representative one that can actually be mailed.
        wz: WZ 2025 codes per row (see :class:`~database.wz.code_store.WZAligned`),
            None until the WZ snapshot is loaded.
        wz_source: The ``WZCodeStore`` *wz* was aligned from (None with no
            *wz*). A background :meth:`FilterEngine.load` aligns the snapshot
            it saw when it started; comparing this with the engine's current
            snapshot shows whether a newer one arrived meanwhile.
        profile_id: The profile whose sent history ``sent_this`` holds.
    """

    store: CompanyColumnStore
    sent_this: dict[int, datetime]
    sent_all: dict[int, datetime]
    sent_this_ts: np.ndarray
    sent_all_ts: np.ndarray
    excluded_elsewhere: Optional[np.ndarray] = None
    wz: Optional[WZAligned] = None
    wz_source: Optional[WZCodeStore] = None
    profile_id: str = ""


@dataclass(frozen=True, eq=False)
class SentHistory:
    """A sent history read off the GUI thread, waiting to be applied.

    Built by :meth:`FilterEngine.read_sent_history`, applied by
    :meth:`FilterEngine.apply_sent_history`.

    Attributes:
        snapshot: The ``FilterContext`` whose rows the timestamps are aligned
            to and whose profile it was read for; a result for an older
            snapshot is not applied.
        sent_this: company_id -> latest sent_at for that profile.
        sent_all: company_id -> latest sent_at across all profiles.
        sent_this_ts: Per-row epoch seconds for ``sent_this`` (NaN = never).
        sent_all_ts: Per-row epoch seconds for ``sent_all`` (NaN = never).
    """

    snapshot: FilterContext
    sent_this: dict[int, datetime]
    sent_all: dict[int, datetime]
    sent_this_ts: np.ndarray
    sent_all_ts: np.ndarray


@dataclass
class EngineParams:
    """All parameters that control which companies are included in a campaign.

    Mirrors CampaignFilterParams but typed for the in-memory engine.

    Attributes:
        campaign_type: ``'email'`` or ``'forms'``.
        profile_id: Active profile UUID (used by per-profile rules).
        require_ceo: Only include companies with CEO name + gender.
        require_website: Only include companies that have a website. Owned by
            the profile's lead mode (``shared/lead_mode.py``), not by a filter
            checkbox — a profile that only mails e-mail addresses drops the
            requirement for every campaign it runs.
        exclude_contacted_months: Per-profile sent-exclusion.
            None = disabled; 0 = exclude ever contacted; N = exclude last N months.
        exclude_contacted_any_months: Cross-profile sent-exclusion (same semantics).
        filter_countries: ISO-2 codes OR-ed; empty list = no filter.
        filter_plz_list: Exact 5-digit PLZ codes OR-ed; empty list = no filter.
        filter_city_tags: LIKE patterns OR-ed; empty list = no filter.
        filter_industry_tags: LIKE patterns OR-ed; empty list = no filter.
        dedup: Deduplication settings; None = all dedup rules disabled.
        manual_excluded_ids: Company IDs the user rejected in the group-review
            dialog; empty = no manual exclusion.
        filter_wz_codes: WZ 2025 codes the profile targets (any level, a code
            covers its subtree); empty = no WZ restriction.
        wz_match: ``'primary'`` (the company's main code must match) or
            ``'any'`` (one of its up to four codes must match).
        wz_invalid: The profile's WZ assignment could not be read; the rule
            then excludes every company (fail closed).
    """

    campaign_type: str = 'email'
    profile_id: str = ''
    require_ceo: bool = True
    require_website: bool = True
    exclude_contacted_months: Optional[int] = 0
    exclude_contacted_any_months: Optional[int] = None
    filter_countries: list[str] = field(default_factory=list)
    filter_plz_list: list[str] = field(default_factory=list)
    filter_city_tags: list[str] = field(default_factory=list)
    filter_industry_tags: list[str] = field(default_factory=list)
    filter_industry_exclude_tags: list[str] = field(default_factory=list)
    filter_source_tags: list[str] = field(default_factory=list)
    dedup: Optional[DeduplicationSettings] = None
    reserved_ids: frozenset[int] = field(default_factory=frozenset)
    manual_excluded_ids: frozenset[int] = field(default_factory=frozenset)
    filter_wz_codes: list[str] = field(default_factory=list)
    wz_match: str = 'primary'
    wz_invalid: bool = False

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
            require_website=filters.get("require_website", True),
            exclude_contacted_months=filters.get("exclude_contacted_months", 0),
            exclude_contacted_any_months=filters.get("exclude_contacted_any_months"),
            filter_countries=filters.get("filter_countries") or [],
            filter_plz_list=filters.get("filter_plz_list") or [],
            filter_city_tags=filters.get("filter_city_tags") or [],
            filter_industry_tags=filters.get("filter_industry_tags") or [],
            filter_industry_exclude_tags=filters.get("filter_industry_exclude_tags") or [],
            filter_source_tags=filters.get("filter_source_tags") or [],
            dedup=filters.get("dedup"),
            manual_excluded_ids=frozenset(filters.get("manual_excluded_ids") or ()),
            filter_wz_codes=list(filters.get("filter_wz_codes") or []),
            wz_match=filters.get("wz_match") or 'primary',
            wz_invalid=bool(filters.get("wz_invalid")),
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


def _cutoff_epoch(months: Optional[int] = None, weeks: Optional[int] = None) -> float:
    """Return the cutoff as epoch seconds (-inf for "ever")."""
    dt = _cutoff(months=months, weeks=weeks)
    return float("-inf") if dt == datetime.min else dt_to_epoch(dt)


def _match_uniques(uniques: list[str], tags: list[str]) -> np.ndarray:
    """Evaluate OR-ed LIKE *tags* against a column's unique values.

    This is the columnar core trick: patterns run against thousands of
    unique strings instead of millions of rows.

    Args:
        uniques: Column's unique string values.
        tags: LIKE patterns (OR-ed).

    Returns:
        bool array aligned with *uniques*.
    """
    return np.fromiter(
        (any(_like_match(u, t) for t in tags) for u in uniques),
        dtype=bool,
        count=len(uniques),
    )


def _dedup_priority(
    ctx: "FilterContext", base: Optional[np.ndarray] = None
) -> Optional[np.ndarray]:
    """Build the per-row ordering key for a dedup rule.

    Dedup groups span the whole dataset, so a group's winner can be a row that
    another filter drops — and then every other member, already excluded as a
    non-winner, disappears with it. Measured on the live database, selecting
    ``source = verbaende.com`` cost 188 Verband rows that lost their website
    group to an ``osm`` company the source filter then removed.

    Ranking already-excluded rows last makes the surviving representative one
    the campaign can actually use, without changing which rows group together.

    Args:
        ctx: Evaluation context; ``excluded_elsewhere`` may be None on the
            first pass or when no other rule is active.
        base: Optional finer-grained tie-break applied within each tier (e.g.
            "has an email"). None = fall back to row order.

    Returns:
        Integer ordering key (lower wins), or None when neither signal applies
        and plain row order is enough.
    """
    blocked = ctx.excluded_elsewhere
    if blocked is None:
        return base
    priority = blocked.astype(np.int64) * 2
    if base is not None:
        priority += base.astype(np.int64)
    return priority


def _dedup_masks(
    keys_sorted: np.ndarray,
    rows_sorted: np.ndarray,
    priority: Optional[np.ndarray],
    recent: Optional[np.ndarray],
    n: int,
) -> np.ndarray:
    """Evaluate a two-pass dedup rule over pre-sorted key entries.

    Pass 1 (raw dedup): within each key group, every non-winner row is
    excluded. Winner per group is the entry with the lowest
    ``(priority, row)`` — row order equals id order in the store, so this
    reproduces the set-based engine's ``min(ids)`` / ``min((priority, id))``.
    Where a row carries several keys, it survives only by winning every group
    it belongs to; the lowest-ranked row of a connected group always does.

    Pass 2 (history dedup): when *recent* is given, ALL rows of any group
    containing a recently-contacted row are excluded (winner included).
    Equivalent to the set-based "collect contacted keys, exclude matching
    companies" but without building a key set: group membership already
    encodes key equality, so one segmented max over the sorted entries
    replaces sorting/searching millions of keys.

    Args:
        keys_sorted: int64 keys, sorted ascending, zeros already removed
            (as returned by ``store.dedup_entries()``).
        rows_sorted: Row index per entry, aligned with *keys_sorted*.
        priority: Optional per-ROW ordering key; lower sorts first (e.g. "has
            email" wins over "no email"). A bool array covers the common
            two-tier case; an integer array expresses more tiers, as the
            organisation rule needs. Must stay below 2^23 so the packed
            ``(priority, row)`` rank cannot overflow. None = row order only.
        recent: Optional per-ROW bool array marking rows whose sent_at
            passed the rule's cutoff. None = no history pass.
        n: Total row count of the store.

    Returns:
        bool mask over *n* rows; True = excluded by this rule.
    """
    mask = np.zeros(n, dtype=bool)
    if keys_sorted.size == 0:
        return mask

    group_start = np.empty(keys_sorted.shape[0], dtype=bool)
    group_start[0] = True
    group_start[1:] = keys_sorted[1:] != keys_sorted[:-1]
    starts = np.flatnonzero(group_start)
    gid = np.cumsum(group_start) - 1

    # Rank encodes (priority, row): rows are < 2^40 in any realistic dataset.
    if priority is None:
        rank = rows_sorted
    else:
        rank = (priority[rows_sorted].astype(np.int64) << 40) + rows_sorted
    winner_rank = np.minimum.reduceat(rank, starts)
    losers = rank != winner_rank[gid]
    mask[rows_sorted[losers]] = True

    if recent is not None:
        recent_entries = recent[rows_sorted].astype(np.int8)
        group_recent = np.maximum.reduceat(recent_entries, starts)
        in_contacted_group = group_recent[gid].astype(bool)
        mask[rows_sorted[in_contacted_group]] = True

    return mask


# ---------------------------------------------------------------------------
# Filter rules
# ---------------------------------------------------------------------------

@runtime_checkable
class FilterRule(Protocol):
    """Protocol for a single filter rule.

    Each rule independently computes the bool mask of rows it excludes.
    Rules are stateless — all inputs come via ``ctx`` and ``params``.
    """

    name: str

    def compute(self, ctx: FilterContext, params: EngineParams) -> np.ndarray:
        """Return the bool mask of rows excluded by this rule.

        Args:
            ctx: Loaded company and sent-history data.
            params: Current filter parameters.

        Returns:
            bool numpy array aligned with store rows.
        """
        ...


class BaseEmailRule:
    """Exclude companies ineligible for an email campaign.

    Excludes companies without an email address and companies with
    junk_website set; a missing website excludes only while
    ``params.require_website`` holds, which is what a profile in e-mail-only
    mode turns off. Always active for ``campaign_type == 'email'``.

    The junk exclusion stays in BOTH modes on purpose: ``junk_website`` marks
    aggregator and parking domains, whose e-mail address belongs to the
    aggregator rather than to the company. Dropping the *website requirement*
    is not the same as trusting a website we already judged worthless — and a
    company with no website at all is never flagged junk, so nothing in
    e-mail-only mode is lost to it.
    """

    name = 'base_email'

    def compute(self, ctx: FilterContext, params: EngineParams) -> np.ndarray:
        s = ctx.store
        mask = (s.email_h == 0) | s.junk
        if params.require_website:
            mask = mask | (s.website_h == 0)
        return mask


class BaseFormsRule:
    """Exclude companies ineligible for a contact-form campaign.

    Excludes companies without a ready contact form or with junk_website set.
    Always active for ``campaign_type == 'forms'``.
    """

    name = 'base_forms'

    def compute(self, ctx: FilterContext, params: EngineParams) -> np.ndarray:
        s = ctx.store
        return ~s.has_form | s.junk


class RequireCEORule:
    """Exclude companies without a validated CEO name and non-null gender.

    Matches the original SQL: ceo_name IS NOT NULL AND ceo_name != 'unavailable'
    AND ceo_gender IS NOT NULL. Active when ``params.require_ceo`` is True.
    ``store.ceo_ok`` already encodes "name valid AND gender present".
    """

    name = 'require_ceo'

    def compute(self, ctx: FilterContext, params: EngineParams) -> np.ndarray:
        s = ctx.store
        if not params.require_ceo:
            return np.zeros(s.n, dtype=bool)
        return ~s.ceo_ok


class SkipThisProfileRule:
    """Exclude companies already contacted via the active profile within N months.

    Uses sent history from the current profile only (``ctx.sent_this_ts``).
    Active when ``params.exclude_contacted_months`` is not None.
    """

    name = 'skip_this'

    def compute(self, ctx: FilterContext, params: EngineParams) -> np.ndarray:
        if params.exclude_contacted_months is None:
            return np.zeros(ctx.store.n, dtype=bool)
        cutoff = _cutoff_epoch(months=params.exclude_contacted_months)
        # NaN (never contacted) compares False against any cutoff, including -inf.
        return ctx.sent_this_ts >= cutoff


class SkipAnyProfileRule:
    """Exclude companies already contacted via ANY profile within N months.

    Uses cross-profile sent history (``ctx.sent_all_ts``).
    Active when ``params.exclude_contacted_any_months`` is not None.
    """

    name = 'skip_any'

    def compute(self, ctx: FilterContext, params: EngineParams) -> np.ndarray:
        if params.exclude_contacted_any_months is None:
            return np.zeros(ctx.store.n, dtype=bool)
        cutoff = _cutoff_epoch(months=params.exclude_contacted_any_months)
        return ctx.sent_all_ts >= cutoff


class GeoRule:
    """Exclude companies that do not match any active geographic/industry filter.

    Each filter type (country, PLZ, city, industry) is OR-ed internally.
    Multiple active types are AND-ed. Empty lists mean "no filter for this type".
    Active when at least one geo/industry filter is non-empty.
    """

    name = 'geo'

    def compute(self, ctx: FilterContext, params: EngineParams) -> np.ndarray:
        s = ctx.store
        mask = np.zeros(s.n, dtype=bool)

        if params.filter_countries:
            col = s.categoricals['country']
            cset = set(params.filter_countries)
            matched = np.fromiter(
                (u.upper() in cset for u in col.uniques),
                dtype=bool, count=len(col.uniques),
            )
            mask |= ~col.lookup_mask(matched)

        if params.filter_plz_list:
            col = s.categoricals['plz']
            exact = frozenset(
                p for p in params.filter_plz_list if not _is_plz_wildcard(p)
            )
            patterns = [p for p in params.filter_plz_list if _is_plz_wildcard(p)]
            matched = np.fromiter(
                (
                    u in exact or any(_like_match(u, p) for p in patterns)
                    for u in col.uniques
                ),
                dtype=bool, count=len(col.uniques),
            )
            mask |= ~col.lookup_mask(matched)

        for col_name, tags in (
            ('city', params.filter_city_tags),
            ('industry', params.filter_industry_tags),
            ('source', params.filter_source_tags),
        ):
            if tags:
                col = s.categoricals[col_name]
                mask |= ~col.lookup_mask(_match_uniques(col.uniques, tags))

        return mask


class IndustryExcludeRule:
    """Exclude companies whose industry matches any of the exclusion patterns.

    Uses the same LIKE-pattern matching as GeoRule's industry include filter,
    but inverts the logic: matching companies are excluded instead of kept.
    Active when ``params.filter_industry_exclude_tags`` is non-empty.
    """

    name = 'industry_exclude'

    def compute(self, ctx: FilterContext, params: EngineParams) -> np.ndarray:
        s = ctx.store
        tags = params.filter_industry_exclude_tags
        if not tags:
            return np.zeros(s.n, dtype=bool)
        col = s.categoricals['industry']
        # Empty industry never matches (_like_match('') is False).
        return col.lookup_mask(_match_uniques(col.uniques, tags))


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

    def compute(self, ctx: FilterContext, params: EngineParams) -> np.ndarray:
        s = ctx.store
        if params.dedup is None or not params.dedup.same_website:
            return np.zeros(s.n, dtype=bool)
        if params.campaign_type == 'email':
            unusable = s.email_h == 0     # no email sorts after has-email
        else:
            unusable = ~s.has_form        # no form sorts after has-form
        priority = _dedup_priority(ctx, unusable)
        keys_sorted, rows_sorted = s.dedup_entries('website')
        return _dedup_masks(keys_sorted, rows_sorted, priority, None, s.n)


class SameOrganisationDedup:
    """Keep one representative company per organisation.

    Where :class:`SameWebsiteDedup` groups on the exact hostname, this rule
    groups on organisation identity, which survives the Zentrale-plus-branch
    structure common among German Verbände: the branches share a name but
    each runs its own hostname and its own mailbox, so hostname equality
    never sees them as one.

    Three keys are grouped at once (any collision groups the rows):

    - registrable domain — collapses ``berlin.jugendverband.example`` into ``jugendverband.example``;
    - mail domain — collapses two mailboxes at the same organisation;
    - name core — the name with the branch marker and region token removed,
      so "DGH Landesverband Bayern" and "DGH Kreisverband Segeberg" meet.

    Keys that identify nothing (freemail, shared web hosts, generic name
    remnants) are zeroed by ``org_key`` and never group anything.

    Within each group the representative is chosen in three tiers, best first:

    1. rows not already excluded by every other active rule — otherwise the
       group's winner can be a row some other filter drops, and the whole
       organisation silently disappears (see ``FilterContext.excluded_elsewhere``);
    2. rows usable for this campaign type — with an email, or a ready form;
    3. lowest ID.

    Active when ``params.dedup.same_organisation`` is True.
    """

    name = 'same_organisation'

    def compute(self, ctx: FilterContext, params: EngineParams) -> np.ndarray:
        s = ctx.store
        if params.dedup is None or not params.dedup.same_organisation:
            return np.zeros(s.n, dtype=bool)
        if params.campaign_type == 'email':
            unusable = s.email_h == 0     # no email sorts after has-email
        else:
            unusable = ~s.has_form        # no form sorts after has-form
        priority = _dedup_priority(ctx, unusable)
        keys_sorted, rows_sorted = s.dedup_entries('organisation')
        return _dedup_masks(keys_sorted, rows_sorted, priority, None, s.n)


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

    def compute(self, ctx: FilterContext, params: EngineParams) -> np.ndarray:
        s = ctx.store
        if params.dedup is None or params.dedup.same_email_months is None:
            return np.zeros(s.n, dtype=bool)

        cutoff = _cutoff_epoch(months=params.dedup.same_email_months)
        recent = ctx.sent_all_ts >= cutoff
        keys_sorted, rows_sorted = s.dedup_entries('email')
        return _dedup_masks(
            keys_sorted, rows_sorted, _dedup_priority(ctx), recent, s.n
        )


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
    ('unavailable', 'unbekannt', 'unknown') are never touched by this rule
    (their ``ceo_h`` key is 0).

    Active when ``params.dedup.same_ceo_months`` is not None.
    """

    name = 'same_ceo'

    def compute(self, ctx: FilterContext, params: EngineParams) -> np.ndarray:
        s = ctx.store
        if params.dedup is None or params.dedup.same_ceo_months is None:
            return np.zeros(s.n, dtype=bool)

        cutoff = _cutoff_epoch(months=params.dedup.same_ceo_months)
        recent = ctx.sent_this_ts >= cutoff
        keys_sorted, rows_sorted = s.dedup_entries('ceo')
        return _dedup_masks(
            keys_sorted, rows_sorted, _dedup_priority(ctx), recent, s.n
        )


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

    def compute(self, ctx: FilterContext, params: EngineParams) -> np.ndarray:
        s = ctx.store
        if params.dedup is None or not params.dedup.same_phone:
            return np.zeros(s.n, dtype=bool)

        # "Ever contacted" — any non-NaN sent timestamp counts.
        recent = ~np.isnan(ctx.sent_all_ts)
        keys_sorted, rows_sorted = s.dedup_entries('phone')
        return _dedup_masks(
            keys_sorted, rows_sorted, _dedup_priority(ctx), recent, s.n
        )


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
       Both key columns are concatenated into ONE grouping pass so that the
       (theoretical) collision of a plz-key with a city-key groups exactly like
       the set-based engine's single key dict did.

    2. History dedup — additionally exclude companies whose address was contacted
       across any profile within ``same_address_weeks`` weeks (0 = ever).
       Uses the same two-key scheme against the sent-history address keys.

    Companies with no address string are never touched by this rule.

    Active when ``params.dedup.same_address_weeks`` is not None.
    """

    name = 'same_address'

    def compute(self, ctx: FilterContext, params: EngineParams) -> np.ndarray:
        s = ctx.store
        if params.dedup is None or params.dedup.same_address_weeks is None:
            return np.zeros(s.n, dtype=bool)

        cutoff = _cutoff_epoch(weeks=params.dedup.same_address_weeks)
        recent = ctx.sent_all_ts >= cutoff
        keys_sorted, rows_sorted = s.dedup_entries('address')
        return _dedup_masks(
            keys_sorted, rows_sorted, _dedup_priority(ctx), recent, s.n
        )


class ReservedIDsRule:
    """Exclude companies reserved by any pending scheduled campaign.

    Note: unlike the set-based engine, reserved IDs that do not exist in the
    loaded dataset are ignored (they never affected ``count()`` anyway and
    the widget shows no marginal for this rule).
    """

    name = 'reserved_ids'

    def compute(self, ctx: FilterContext, params: EngineParams) -> np.ndarray:
        if not params.reserved_ids:
            return np.zeros(ctx.store.n, dtype=bool)
        return ctx.store.mask_for_ids(params.reserved_ids)


class ManualExcludedIDsRule:
    """Exclude companies the user rejected in the group-review dialog.

    The dialog groups companies by the "first N words of the name match"
    key users ask for. That key is far too coarse to apply automatically —
    at N=3 it collects 205 unrelated medical societies into one group — so
    it never becomes a filter of its own. Instead the user confirms which
    groups to collapse and the resulting IDs arrive here as a plain set.

    Active when ``params.manual_excluded_ids`` is non-empty.
    """

    name = 'manual_excluded'

    def compute(self, ctx: FilterContext, params: EngineParams) -> np.ndarray:
        if not params.manual_excluded_ids:
            return np.zeros(ctx.store.n, dtype=bool)
        return ctx.store.mask_for_ids(params.manual_excluded_ids)


class WZCodeRule:
    """Exclude companies whose WZ 2025 codes miss the profile's target industries.

    A target code covers its subtree. With ``wz_match='primary'`` the
    company's primary code must lie in a covered subtree, with ``'any'`` one of
    its up to four codes. A company not analysed yet, or refused, has no code
    and is excluded; so is everything while the WZ snapshot is not loaded —
    the campaign must never fall back to "all industries" silently — and
    everything when the profile's assignment is broken (``wz_invalid``).

    Active when ``params.filter_wz_codes`` is non-empty or ``wz_invalid``.
    """

    name = 'wz_codes'

    def compute(self, ctx: FilterContext, params: EngineParams) -> np.ndarray:
        if ctx.wz is None or params.wz_invalid:
            return np.ones(ctx.store.n, dtype=bool)
        covered = WZNodeIndex.default().covered_mask(params.filter_wz_codes)
        if params.wz_match == 'any':
            ok = covered[ctx.wz.codes].any(axis=1)
        else:
            ok = covered[ctx.wz.codes[:, 0]]
        return ~ok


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
    SameOrganisationDedup(),
    SameEmailDedup(),
    SameCEODedup(),
    SamePhoneDedup(),
    SameAddressDedup(),
    ReservedIDsRule(),
    ManualExcludedIDsRule(),
    WZCodeRule(),
]

_RULE_MAP: dict[str, FilterRule] = {r.name: r for r in _ALL_RULES}

#: Rules whose masks read ctx.sent_this_ts / ctx.sent_all_ts. Only these
#: become stale when sent history is reloaded; company-data rules
#: (base/geo/website-dedup/reserved) survive a sent-history refresh.
_SENT_DEPENDENT_RULES: frozenset[str] = frozenset({
    'skip_this', 'skip_any', 'same_email', 'same_ceo',
    'same_phone', 'same_address',
})


#: Rules that read the other rules' masks via ``ctx.excluded_elsewhere`` and so
#: run in a second evaluation phase. Every dedup rule qualifies: each picks one
#: winner per group across the whole dataset, and a winner another filter drops
#: takes its whole group with it (see :func:`_dedup_priority`).
_CONTEXT_DEPENDENT_RULES: frozenset[str] = frozenset({
    'same_website', 'same_organisation', 'same_email',
    'same_ceo', 'same_phone', 'same_address',
})


def _mask_fingerprint(mask: np.ndarray) -> int:
    """Return a cheap order-sensitive hash of a bool *mask*.

    Used as a cache-key component for rules whose output depends on another
    rule's mask. Packing to bits keeps this ~n/8 bytes — 160 KB at 1.3M rows,
    hashed in well under a millisecond, so it stays clear of the per-keystroke
    recompute budget.
    """
    return hash(np.packbits(mask).tobytes())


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
    if name == 'base_email':
        # NOT an empty key: the rule reads require_website, so an empty key
        # would serve the cached mask from the other mode and switching the
        # profile's lead mode would change nothing on screen.
        key = (params.require_website,)
    elif name == 'base_forms':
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
            tuple(sorted(params.filter_source_tags)),
        )
    elif name == 'industry_exclude':
        key = (tuple(sorted(params.filter_industry_exclude_tags)),)
    elif name == 'same_website':
        key = (d.same_website if d else False, params.campaign_type)
    elif name == 'same_organisation':
        key = (d.same_organisation if d else False, params.campaign_type)
    elif name == 'same_email':
        key = (d.same_email_months if d else None,)
    elif name == 'same_ceo':
        key = (d.same_ceo_months if d else None,)
    elif name == 'same_phone':
        key = (d.same_phone if d else False,)
    elif name == 'same_address':
        key = (d.same_address_weeks if d else None,)
    elif name == 'reserved_ids':
        # frozenset hashes order-independently and caches its own hash —
        # avoids an O(k log k) sort on every recompute (UI keystroke).
        key = (params.reserved_ids,)
    elif name == 'manual_excluded':
        key = (params.manual_excluded_ids,)
    elif name == 'wz_codes':
        # The WZ data itself is not part of the key: set_wz_store() drops
        # this rule's cached mask when new codes arrive.
        key = (tuple(sorted(params.filter_wz_codes)), params.wz_match, params.wz_invalid)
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
            params.filter_source_tags]):
        names.append('geo')
    if params.filter_industry_exclude_tags:
        names.append('industry_exclude')

    if params.dedup:
        if params.dedup.same_website:
            names.append('same_website')
        if params.dedup.same_organisation:
            names.append('same_organisation')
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
    if params.manual_excluded_ids:
        names.append('manual_excluded')
    if params.filter_wz_codes or params.wz_invalid:
        names.append('wz_codes')

    return names


class FilterEngine:
    """In-memory campaign filter engine (columnar backend).

    Loads company and sent-history data once from the DB into a
    :class:`CompanyColumnStore`, then evaluates all filter rules as
    vectorised numpy masks. Counts and marginal contributions come from
    a per-row coverage counter — no further DB queries.

    Usage::

        engine = FilterEngine()
        engine.load(db, profile_uuid)
        engine.recompute_all(params)

        total = engine.count()
        ceo_marginal = engine.marginal('require_ceo')
        ids = engine.get_included()  # pass to db.companies.get_companies_by_ids()
    """

    def __init__(self, data_cache: Optional[AppDataCache] = None) -> None:
        self._ctx: Optional[FilterContext] = None
        self._cache: dict[str, np.ndarray] = {}
        self._hash_cache: dict[str, int] = {}  # rule_name → hash of its last params
        self._active: list[str] = []
        self._loaded: bool = False
        # Coverage = per-row count of active rules excluding that row.
        # count()/marginal()/get_included() derive from it in O(n) once;
        # _coverage_stamp detects external cache invalidation (main_window
        # clears engine._cache directly on data refresh).
        self._coverage: Optional[np.ndarray] = None
        self._coverage_stamp: Optional[tuple] = None
        # Optional AppDataCache: when present, load()/read_sent_history()
        # route through it instead of hitting the DB directly. Cache misses
        # still trigger a DB load, so behaviour is identical when data is
        # stale — only the hit path is faster.
        self._data_cache = data_cache
        # WZ 2025 codes snapshot (separate loader, refreshed on its own
        # schedule); re-aligned to the company rows on every load().
        self._wz_store: Optional[WZCodeStore] = None

    def set_data_cache(self, data_cache: Optional[AppDataCache]) -> None:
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
        return self._ctx.store.n

    def load(self, db: Database, profile_id: str) -> None:
        """Load company data and sent history from *db* into memory, synchronously.

        :meth:`build_context` then :meth:`install`, on the calling thread. The
        app's background load (``FilterEngineLoader``) builds on its thread
        and installs on the GUI thread instead. After loading, call
        ``recompute_all(params)`` to evaluate rules.

        Args:
            db: A ``Database``; reads ``db.filter_data``
                (``load_filter_data_columnar()``, ``load_sent_history()``,
                ``load_sent_history_all_profiles()``).
            profile_id: Active profile UUID.
        """
        try:
            ctx = self.build_context(db, profile_id)
        except Exception as exc:
            logger.error(f"FilterEngine.load failed: {exc}")
            ctx = None
        self.install(ctx)

    def build_context(self, db: Database, profile_id: str) -> FilterContext:
        """Read a new company snapshot with its sent history; the engine is not changed.

        Safe on a background thread: it only reads (the ``AppDataCache``
        locks itself) and aligns the WZ codes it sees now.

        Args:
            db: A ``Database`` of the calling thread.
            profile_id: Active profile UUID.

        Returns:
            The snapshot, for :meth:`install`.

        Raises:
            Exception: Whatever the database read raises.
        """
        if self._data_cache is not None:
            get_store = getattr(self._data_cache, 'get_company_store', None)
            if callable(get_store):
                store = get_store(db)
            else:
                store = CompanyColumnStore.from_records(self._data_cache.get_companies(db))
            sent_this = self._data_cache.get_sent_history(db, profile_id)
            sent_all = self._data_cache.get_sent_history_all_profiles(db)
        else:
            store = build_store_from_db(db)
            sent_this = db.filter_data.load_sent_history(profile_id)
            sent_all = db.filter_data.load_sent_history_all_profiles()
        # Prebuild dedup sort orders here — on the loader thread, so the
        # first UI recompute is cheap.
        store.warm_dedup_orders()
        wz_store = self._wz_store
        return FilterContext(
            store=store,
            sent_this=sent_this,
            sent_all=sent_all,
            sent_this_ts=store.timestamps_for(sent_this),
            sent_all_ts=store.timestamps_for(sent_all),
            wz=wz_store.aligned_to(store) if wz_store is not None else None,
            wz_source=wz_store,
            profile_id=profile_id,
        )

    def install(self, ctx: Optional[FilterContext]) -> None:
        """Use a snapshot from :meth:`build_context`; every rule mask is dropped.

        Args:
            ctx: The snapshot, or None when the load failed: the engine is
                then not loaded (callers check :attr:`is_loaded`).
        """
        if ctx is None:
            self._loaded = False
            return
        self._ctx = ctx
        self._cache = {}
        self._hash_cache = {}
        self._active = []
        self._coverage = None
        self._coverage_stamp = None
        self._loaded = True
        logger.info(
            f"FilterEngine loaded: {ctx.store.n} companies (~{ctx.store.nbytes / 1e6:.0f} MB), "
            f"{len(ctx.sent_this)} this-profile sent, {len(ctx.sent_all)} all-profile sent"
        )

    def read_sent_history(self, db: Database) -> Optional[SentHistory]:
        """Read the sent history for the loaded companies; the engine is not changed.

        Safe on any thread: it only reads (the ``AppDataCache`` locks itself)
        and aligns the result to the company snapshot it saw. Apply it on the
        GUI thread with :meth:`apply_sent_history`. It is read for the profile
        the loaded snapshot belongs to: a profile switch reloads the engine,
        and a result for the old snapshot is then not applied.

        Args:
            db: A ``Database`` of the calling thread (reads ``db.filter_data``
                or goes through the attached ``AppDataCache``).

        Returns:
            The history, or None before the first :meth:`load`.

        Raises:
            Exception: Whatever the database read raises; nothing was changed.
        """
        ctx = self._ctx
        if ctx is None:
            return None
        profile_id = ctx.profile_id
        if self._data_cache is not None:
            sent_this = self._data_cache.get_sent_history(db, profile_id)
            sent_all = self._data_cache.get_sent_history_all_profiles(db)
        else:
            sent_this = db.filter_data.load_sent_history(profile_id)
            sent_all = db.filter_data.load_sent_history_all_profiles()
        return SentHistory(
            snapshot=ctx,
            sent_this=sent_this,
            sent_all=sent_all,
            sent_this_ts=ctx.store.timestamps_for(sent_this),
            sent_all_ts=ctx.store.timestamps_for(sent_all),
        )

    def apply_sent_history(self, history: Optional[SentHistory]) -> bool:
        """Use a sent history from :meth:`read_sent_history`; call on the GUI thread.

        Only the sent-dependent rule masks are dropped: geo, dedup-website and
        base masks depend solely on company data and stay cached, so the next
        :meth:`recompute_all` re-evaluates 6 rules instead of 13.

        Args:
            history: The result of :meth:`read_sent_history`, or None.

        Returns:
            True when applied. False for None, or for a stale result read
            for another company snapshot (the engine reloaded meanwhile, for
            new data or another profile). A stale result changes nothing.
        """
        ctx = self._ctx
        if history is None or history.snapshot is not ctx:
            return False
        ctx.sent_this = history.sent_this
        ctx.sent_all = history.sent_all
        ctx.sent_this_ts = history.sent_this_ts
        ctx.sent_all_ts = history.sent_all_ts
        for name in _SENT_DEPENDENT_RULES:
            self._cache.pop(name, None)
            self._hash_cache.pop(name, None)
        self._coverage = None
        self._coverage_stamp = None
        logger.debug("FilterEngine: sent history applied")
        return True

    def set_wz_store(self, wz_store: Optional[WZCodeStore],
                     aligned: Optional[WZAligned] = None,
                     aligned_store: object = None) -> None:
        """Use a new WZ 2025 codes snapshot without reloading the companies.

        Aligns it to the loaded company rows and drops only the ``wz_codes``
        rule's cached mask, like :meth:`apply_sent_history` does for the
        sent-dependent rules. A later :meth:`load` re-aligns it to the new
        company rows.

        Args:
            wz_store: The snapshot, or None to forget it (the rule then
                excludes everything while active).
            aligned: The snapshot already aligned off the GUI thread; used
                only when *aligned_store* is the store loaded now.
            aligned_store: The company store *aligned* was computed for.
        """
        self._wz_store = wz_store
        if self._ctx is not None:
            if wz_store is None:
                self._ctx.wz = None
            elif aligned is not None and aligned_store is self._ctx.store:
                self._ctx.wz = aligned
            else:
                self._ctx.wz = wz_store.aligned_to(self._ctx.store)
            self._ctx.wz_source = wz_store
        self._cache.pop('wz_codes', None)
        self._hash_cache.pop('wz_codes', None)
        self._coverage = None
        self._coverage_stamp = None

    def realign_wz_if_stale(self) -> bool:
        """Align the current WZ snapshot when the loaded rows hold another one.

        :meth:`load` runs off the GUI thread and aligns the snapshot it saw
        when it started; a :meth:`set_wz_store` during the load lands on the
        rows being replaced. Call this after a load: it aligns the newest
        snapshot to the new rows when they were aligned from an older one
        (or from none).

        Returns:
            True when it re-aligned (counts must be refreshed).
        """
        if self._ctx is None or self._ctx.wz_source is self._wz_store:
            return False
        self.set_wz_store(self._wz_store)
        return True

    @property
    def company_store(self) -> Optional[CompanyColumnStore]:
        """The loaded company snapshot (read-only use), None before a load."""
        return self._ctx.store if self._ctx is not None else None

    @property
    def wz_store(self) -> Optional[WZCodeStore]:
        """The WZ snapshot last given to :meth:`set_wz_store`."""
        return self._wz_store

    def wz_not_analysed(self) -> Optional[int]:
        """Non-junk companies with a website and no WZ verdict yet.

        Returns:
            The count, or None while companies or WZ codes are not loaded.
        """
        if self._ctx is None or self._ctx.wz is None:
            return None
        store = self._ctx.store
        pending = (store.website_h != 0) & ~store.junk & ~self._ctx.wz.analysed
        return int(np.count_nonzero(pending))

    @property
    def has_wz(self) -> bool:
        """True when WZ codes are aligned to the loaded companies."""
        return self._ctx is not None and self._ctx.wz is not None

    def wz_marginal(self) -> Optional[tuple[int, int]]:
        """Companies only the WZ rule excludes, and how many are not analysed.

        Returns:
            ``(excluded, of which not analysed yet)``; None while the rule is
            inactive.
        """
        if self._ctx is None or 'wz_codes' not in self._active:
            return None
        coverage = self._ensure_coverage()
        mask = self._cache.get('wz_codes')
        if coverage is None or mask is None:
            return (0, 0)
        only_wz = mask & (coverage == 1)
        if self._ctx.wz is None:
            return (int(np.count_nonzero(only_wz)), int(np.count_nonzero(only_wz)))
        pending = only_wz & ~self._ctx.wz.analysed
        return (int(np.count_nonzero(only_wz)), int(np.count_nonzero(pending)))

    def invalidate(self) -> None:
        """Drop all cached rule masks; next ``recompute_all()`` rebuilds them.

        Public replacement for callers that used to clear ``engine._cache``
        directly (e.g. after reserved-IDs changes). Company data and sent
        history stay loaded — only rule results are discarded.
        """
        self._cache = {}
        self._hash_cache = {}
        self._coverage = None
        self._coverage_stamp = None

    def recompute_all(self, params: EngineParams) -> None:
        """Evaluate all filter rules for *params* and cache results.

        This is the hot path — called on every filter change. Vectorised
        numpy rule evaluation keeps it fast even at millions of companies.
        Call ``count()`` and ``marginal()`` after this to read results.

        Args:
            params: Current filter parameters from the UI.
        """
        if self._ctx is None:
            logger.debug("FilterEngine.recompute_all called before load()")
            return

        self._active = _active_rule_names(params)
        skipped = 0

        # Two phases: the dedup rules pick their surviving representative from
        # rows the other rules keep, so they must see those masks first.
        # Within a phase evaluation order does not matter.
        deferred = [n for n in self._active if n in _CONTEXT_DEPENDENT_RULES]
        first_pass = [n for n in self._active if n not in _CONTEXT_DEPENDENT_RULES]

        for name in first_pass:
            skipped += self._compute_rule(name, params, extra_hash=0)

        if deferred:
            self._ctx.excluded_elsewhere = self._union_of(first_pass)
            # The deferred masks depend on that union, not only on params, so
            # the union joins their cache key — otherwise editing a PLZ would
            # serve a stale organisation mask.
            extra = _mask_fingerprint(self._ctx.excluded_elsewhere)
            for name in deferred:
                skipped += self._compute_rule(name, params, extra_hash=extra)
        else:
            self._ctx.excluded_elsewhere = None

        self._rebuild_coverage()
        if skipped:
            logger.debug("recompute_all: %d/%d rules skipped (cache hit)", skipped, len(self._active))

    def _compute_rule(self, name: str, params: EngineParams, extra_hash: int) -> int:
        """Evaluate one rule unless its cached mask is still valid.

        Args:
            name: Rule name.
            params: Current filter parameters.
            extra_hash: Extra cache-key component for rules that also depend on
                other rules' output (0 when the rule depends only on params).

        Returns:
            1 if the cached mask was reused, 0 if the rule was recomputed.
        """
        rule = _RULE_MAP.get(name)
        if rule is None or self._ctx is None:
            return 0
        h = _rule_params_hash(name, params) ^ extra_hash
        if self._hash_cache.get(name) == h and name in self._cache:
            return 1
        try:
            self._cache[name] = rule.compute(self._ctx, params)
            self._hash_cache[name] = h
        except Exception as exc:
            logger.error(f"FilterRule '{name}' compute failed: {exc}")
            self._cache[name] = np.zeros(self._ctx.store.n, dtype=bool)
        return 0

    def _union_of(self, names: list[str]) -> np.ndarray:
        """Return the OR of the cached masks for *names*."""
        n = self._ctx.store.n if self._ctx else 0
        union = np.zeros(n, dtype=bool)
        for name in names:
            mask = self._cache.get(name)
            if mask is not None:
                union |= mask
        return union

    def _rebuild_coverage(self) -> None:
        """Recompute the per-row active-rule exclusion counter."""
        if self._ctx is None:
            return
        n = self._ctx.store.n
        coverage = np.zeros(n, dtype=np.uint8)
        for name in self._active:
            mask = self._cache.get(name)
            if mask is not None:
                coverage += mask
        self._coverage = coverage
        self._coverage_stamp = self._stamp()

    def _stamp(self) -> tuple:
        """Cheap fingerprint of cache identity used to detect external clears."""
        return (id(self._cache), len(self._cache), tuple(self._active))

    def _ensure_coverage(self) -> Optional[np.ndarray]:
        """Return an up-to-date coverage array, rebuilding if stale."""
        if self._ctx is None:
            return None
        if self._coverage is None or self._coverage_stamp != self._stamp():
            self._rebuild_coverage()
        return self._coverage

    def count(self) -> int:
        """Return the number of companies that pass all active filters.

        Returns:
            Integer count; 0 if no data loaded.
        """
        coverage = self._ensure_coverage()
        if coverage is None:
            return 0
        return int(np.count_nonzero(coverage == 0))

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
        coverage = self._ensure_coverage()
        mask = self._cache.get(rule_name)
        if coverage is None or mask is None:
            return 0
        # Rows excluded by this rule and by NO other active rule.
        return int(np.count_nonzero(mask & (coverage == 1)))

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
        mask = self._cache.get(rule_name)
        if mask is None:
            return 0
        return int(np.count_nonzero(mask))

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
        col = self._ctx.store.categoricals['plz']
        exact = frozenset(p for p in plz_list if not _is_plz_wildcard(p))
        patterns = [p for p in plz_list if _is_plz_wildcard(p)]
        return sum(
            1 for u in col.uniques
            if u and (u in exact or any(_like_match(u, p) for p in patterns))
        )

    def excluding_rules(self, ids: Iterable[int]) -> dict[int, list[str]]:
        """Return, per company ID, the active rules that exclude it.

        Turns "excluded by the campaign rules" into "excluded by *this* rule",
        which is the difference between a user shrugging at a dialog and
        knowing what to change. Reads the masks cached by the last
        :meth:`recompute_all`, so it costs nothing extra.

        Args:
            ids: Company IDs to explain.

        Returns:
            ``{company_id: [rule names]}`` for the IDs the snapshot knows.
            An ID mapping to an empty list passes every rule; IDs missing from
            the snapshot are absent from the result.
        """
        if self._ctx is None:
            return {}
        id_list = list(ids)
        rows = self._ctx.store.rows_for_ids(id_list)
        if not rows.size:
            return {}

        known = self._ctx.store.ids[rows]
        result: dict[int, list[str]] = {int(cid): [] for cid in known}
        for name in self._active:
            mask = self._cache.get(name)
            if mask is None:
                continue
            for row, cid in zip(rows, known):
                if bool(mask[int(row)]):
                    result[int(cid)].append(name)
        return result

    def known_ids(self, ids: Iterable[int]) -> set[int]:
        """Return which of *ids* exist in the loaded snapshot.

        The store is a snapshot taken at load time, so companies inserted
        afterwards (e.g. by a discovery run) are absent from it. Callers that
        filter an externally supplied ID list need to tell "excluded by a rule"
        apart from "not in the snapshot yet" — otherwise every freshly inserted
        company silently disappears.

        Args:
            ids: Company IDs to test.

        Returns:
            The subset of *ids* present in the snapshot; empty when no data is
            loaded.
        """
        if self._ctx is None:
            return set()
        rows = self._ctx.store.rows_for_ids(ids)
        if not rows.size:
            return set()
        return set(self._ctx.store.ids[rows].tolist())

    def count_included(self, ids: Iterable[int]) -> int:
        """Return how many of *ids* pass all active filters.

        Lets a caller take an extra ID set off :meth:`count` without
        materialising :meth:`get_included` — the campaign filter does this for
        companies held by a running campaign on every filter change.

        Args:
            ids: Company IDs to test; IDs absent from the snapshot are ignored.

        Returns:
            Number of *ids* currently included; 0 when no data is loaded.
        """
        coverage = self._ensure_coverage()
        if coverage is None or self._ctx is None:
            return 0
        rows = self._ctx.store.rows_for_ids(ids)
        if not rows.size:
            return 0
        return int(np.count_nonzero(coverage[rows] == 0))

    def get_included(self) -> list[int]:
        """Return sorted list of company IDs that pass all active filters.

        Pass this to ``db.companies.get_companies_by_ids()`` to fetch full company data.

        Returns:
            Sorted list of included company IDs.
        """
        coverage = self._ensure_coverage()
        if coverage is None or self._ctx is None:
            return []
        # store.ids is sorted ascending, so the result is sorted too.
        return self._ctx.store.ids[coverage == 0].tolist()
