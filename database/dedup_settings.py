"""Deduplication settings dataclass for campaign filters.

No Qt or DB dependencies — importable from workers, UI, and DB layers.
"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass
class DeduplicationSettings:
    """Configuration for all five campaign deduplication rules.

    Each rule can be independently enabled/disabled with an optional
    time threshold (months or weeks). Disabled rules are ignored in SQL
    query building.

    Attributes:
        same_website: Skip all but the lowest-ID company per unique website
            (prevents contacting the same business under two DB records).
        same_organisation: Skip all but one company per organisation, where
            "same organisation" means a shared registrable domain, a shared
            (non-freemail) mail domain, or the same branch-stripped name core.
            Catches the Zentrale-plus-Landesverband structure that
            ``same_website`` cannot see, because each branch has its own
            hostname and mailbox. See ``shared/org_key.py``.
        same_email_months: Skip if ANY company sharing this email was contacted
            within N months across all profiles.
            None = rule disabled; 0 = "ever contacted"; N>0 = within N months.
        same_ceo_months: Skip if a company with the same CEO name was contacted
            within N months in the current profile.
            None = disabled; 0 = ever; N>0 = N months.
        same_phone: Skip if ANY company with this phone number was ever
            contacted (across all profiles). Simple on/off.
        same_address_weeks: Skip if ANY company at this address was contacted
            within N weeks across all profiles.
            None = disabled; N>0 = N weeks.
    """

    same_website: bool = True
    same_organisation: bool = True
    same_email_months: int | None = None
    same_ceo_months: int | None = None
    same_phone: bool = False
    same_address_weeks: int | None = None

    def to_dict(self) -> dict:
        """Serialise to a JSON-safe dict for config persistence."""
        return {
            "same_website":      self.same_website,
            "same_organisation": self.same_organisation,
            "same_email_months": self.same_email_months,
            "same_ceo_months":   self.same_ceo_months,
            "same_phone":        self.same_phone,
            "same_address_weeks": self.same_address_weeks,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "DeduplicationSettings":
        """Restore from a persisted dict. Unknown keys are ignored."""
        return cls(
            same_website=bool(data.get("same_website", True)),
            same_organisation=bool(data.get("same_organisation", True)),
            same_email_months=data.get("same_email_months"),
            same_ceo_months=data.get("same_ceo_months"),
            same_phone=bool(data.get("same_phone", False)),
            same_address_weeks=data.get("same_address_weeks"),
        )
