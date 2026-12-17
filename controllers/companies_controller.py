"""The UI's way to the companies repository.

The DB Tools window (OSM import, AI Enricher, e-mail import) and the tag
autocomplete reach ``db.companies`` only through this controller. Every
method is a one-line pass-through on the calling (GUI) thread with no error
handling of its own: each UI call site handles its own failures.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Optional

if TYPE_CHECKING:
    from database.connection import Database


class CompaniesController:
    """Company counts, autocomplete values and the e-mail import's writes.

    Args:
        db: The connected ``Database``.
    """

    def __init__(self, db: Database) -> None:
        self._db = db

    def set_db(self, db: Database) -> None:
        """Swap the database after a reconnect.

        Args:
            db: New connected ``Database``.
        """
        self._db = db

    def count_companies_with_filters(
        self,
        filter_countries: list[str] | None = None,
        filter_plz_list: list[str] | None = None,
        filter_city_tags: list[str] | None = None,
        filter_industry_tags: list[str] | None = None,
        filter_source_tags: list[str] | None = None,
    ) -> int:
        """Count companies matching geo / industry / source filters.

        Args:
            filter_countries: ISO country codes, e.g. ``['DE', 'AT']``.
            filter_plz_list: Exact 5-digit PLZ values.
            filter_city_tags: LIKE patterns for city.
            filter_industry_tags: LIKE patterns for industry.
            filter_source_tags: Exact source values.

        Returns:
            The number of matching companies.
        """
        return self._db.companies.count_companies_with_filters(
            filter_countries=filter_countries,
            filter_plz_list=filter_plz_list,
            filter_city_tags=filter_city_tags,
            filter_industry_tags=filter_industry_tags,
            filter_source_tags=filter_source_tags,
        )

    def get_distinct_values(self, column: str, pattern: str, limit: int = 15) -> list[str]:
        """Return distinct non-empty values of *column* matching *pattern*.

        Args:
            column: A column the repository allows for autocomplete.
            pattern: LIKE pattern including wildcards, e.g. ``'%Berlin%'``.
            limit: Maximum values to return.

        Returns:
            Sorted matching values.
        """
        return self._db.companies.get_distinct_values(column, pattern, limit)

    def replace_company_sources(
        self, changes: list[tuple[int, Optional[str], Optional[str]]]
    ) -> list[int]:
        """Set ``companies.source`` per company, only where it is still as expected.

        Args:
            changes: ``(company_id, expected_old_source, new_source)`` triples.

        Returns:
            Ids of the companies whose source was changed.
        """
        return self._db.companies.replace_company_sources(changes)

    def delete_imported_companies(self, ids: list[int]) -> tuple[int, int]:
        """Delete the companies of an import again (its undo).

        Args:
            ids: Company ids to remove.

        Returns:
            ``(deleted, kept)``: rows removed, and rows kept because something
            already references them.
        """
        return self._db.companies.delete_imported_companies(ids)
