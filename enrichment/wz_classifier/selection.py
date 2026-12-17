#!/usr/bin/env python3
"""Which companies a WZ pipeline works on: a scope narrowed by a filter.

The AI Enricher tab selects companies with one shared filter (country,
industry, source, PLZ) for every enrichment task. A WZ pipeline takes the
same filter on top of a whitelisted scope (:mod:`scope`), so the full run
is ``all_sites`` with an empty filter and a pilot is the same scope with a
PLZ or two. The command line can also pin a drawn ``--sample``.

Only the scope becomes SQL text; ``WzStore._wz_selection_sql``
binds every filter value as a parameter. Junk-flagged websites
(``junk_website``) are never selected, whatever the scope.
"""
from __future__ import annotations

from dataclasses import dataclass

from database.wz.scope import scope_sql

#: The scope of the full run.
FULL_SCOPE = "all_sites"


@dataclass(frozen=True)
class WZSelection:
    """A scope narrowed by the AI Enricher tab's shared filter.

    Attributes:
        scope: A key of ``scope.SCOPES``.
        countries: ISO country codes; empty means any.
        industries: LIKE patterns over ``companies.industry``.
        sources: LIKE patterns over ``companies.source``.
        plz: Exact PLZ values or LIKE patterns.
        websites: A drawn sample's websites, or None for the whole selection.
    """

    scope: str = FULL_SCOPE
    countries: tuple[str, ...] = ()
    industries: tuple[str, ...] = ()
    sources: tuple[str, ...] = ()
    plz: tuple[str, ...] = ()
    websites: tuple[str, ...] | None = None

    def __post_init__(self) -> None:
        """Refuse an unknown scope at once, not at the first query.

        Raises:
            ValueError: The scope is not a known scope name.
        """
        scope_sql(self.scope)

    @classmethod
    def from_filter(cls, *, countries=None, industries=None, sources=None,
                    plz=None, scope: str = FULL_SCOPE) -> WZSelection:
        """Build a selection from the tab's filter lists.

        Args:
            countries: Country codes, or None.
            industries: Industry patterns, or None.
            sources: Source patterns, or None.
            plz: PLZ values or patterns, or None.
            scope: The scope.

        Returns:
            The selection; blank entries are dropped.
        """
        def clean(values) -> tuple[str, ...]:
            return tuple(str(v).strip() for v in values or () if str(v).strip())

        return cls(scope=scope, countries=clean(countries),
                   industries=clean(industries), sources=clean(sources),
                   plz=clean(plz))

    def describe(self) -> str:
        """One line for logs and the run's notes."""
        parts = [f"scope {self.scope}"]
        for name, values in (("country", self.countries),
                             ("industry", self.industries),
                             ("source", self.sources), ("PLZ", self.plz)):
            if values:
                shown = ", ".join(values[:5]) + (" …" if len(values) > 5 else "")
                parts.append(f"{name} {shown}")
        if self.websites is not None:
            parts.append(f"{len(self.websites):,} sampled websites")
        return "; ".join(parts)

    def note(self) -> dict:
        """The selection for a run's notes (a sample by its size only)."""
        note = {"scope": self.scope, "countries": list(self.countries),
                "industries": list(self.industries),
                "sources": list(self.sources), "plz": list(self.plz)}
        if self.websites is not None:
            note["sample_websites"] = len(self.websites)
        return note
