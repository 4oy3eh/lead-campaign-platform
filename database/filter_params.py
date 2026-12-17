"""Campaign filter parameters dataclass.

No Qt or DB dependencies — importable from workers, UI, and DB layers.

To add a new filter:
  1. Add a field here with a sensible default.
  2. Read it in the in-memory campaign filter (``database/filter_engine.py``).
  3. Update ``CampaignFilterWidget.get_filters()`` to expose it in the UI.
  4. Update ``CampaignFilterParams.from_filters_dict()`` to extract it.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

from database.dedup_settings import DeduplicationSettings


@dataclass
class CampaignFilterParams:
    """All parameters that control which companies are included in a campaign.

    Separates *user-facing filter state* (what the UI configures) from
    *runtime context* (profile UUID, test email) so that DB methods accept
    a single object instead of ~10 individual keyword arguments.

    Attributes:
        campaign_type: ``'email'`` or ``'forms'`` — which base conditions apply.
        profile_name: Active profile UUID; required for per-profile sent-exclusion.
        test_email: Override recipient address (test mode only). Ignored by builders.
        require_ceo: Only include companies with a validated CEO name + gender.
        require_website: Only include companies that have a website. Owned by
            the profile's lead mode (``shared/lead_mode.py``); a profile that
            only mails e-mail addresses drops the requirement.
        exclude_contacted_months: Per-profile sent-exclusion.
            ``None`` = no exclusion; ``0`` = exclude ever contacted;
            ``N > 0`` = exclude contacted in last N months.
        exclude_contacted_any_months: Cross-profile sent-exclusion (same semantics).
        filter_countries: ISO-2 country codes, OR-ed. ``None`` = no filter.
        filter_plz_list: Exact 5-digit PLZ codes, OR-ed. ``None`` = no filter.
        filter_city_tags: LIKE patterns for city, OR-ed. ``None`` = no filter.
        filter_industry_tags: LIKE patterns for industry, OR-ed. ``None`` = no filter.
        filter_source_tags: Exact source values, OR-ed. ``None`` = no filter.
        dedup: Deduplication rules. ``None`` = deduplication disabled.
    """

    campaign_type: str = 'email'
    profile_name: Optional[str] = None
    test_email: Optional[str] = None

    require_ceo: bool = True
    require_website: bool = True
    exclude_contacted_months: Optional[int] = 0
    exclude_contacted_any_months: Optional[int] = None

    filter_countries: Optional[list[str]] = None
    filter_plz_list: Optional[list[str]] = None
    filter_city_tags: Optional[list[str]] = None
    filter_industry_tags: Optional[list[str]] = None
    filter_source_tags: Optional[list[str]] = None

    dedup: Optional[DeduplicationSettings] = None

    @classmethod
    def from_filters_dict(cls, filters: dict) -> "CampaignFilterParams":
        """Build a ``CampaignFilterParams`` from a ``get_filters()`` dict.

        Fields not present in *filters* fall back to class defaults.
        ``profile_name``, ``test_email``, and ``campaign_type`` are NOT set here
        — the caller must set them after construction.

        Args:
            filters: Dict returned by ``CampaignFilterWidget.get_filters()``.

        Returns:
            New ``CampaignFilterParams`` instance.
        """
        return cls(
            require_ceo=filters.get("require_ceo", True),
            require_website=filters.get("require_website", True),
            exclude_contacted_months=filters.get("exclude_contacted_months", 0),
            exclude_contacted_any_months=filters.get("exclude_contacted_any_months"),
            filter_countries=filters.get("filter_countries") or None,
            filter_plz_list=filters.get("filter_plz_list") or None,
            filter_city_tags=filters.get("filter_city_tags") or None,
            filter_industry_tags=filters.get("filter_industry_tags") or None,
            filter_source_tags=filters.get("filter_source_tags") or None,
            dedup=filters.get("dedup"),
        )
