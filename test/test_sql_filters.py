"""``database/sql_filters.py``: the pure SQL building blocks (no database)."""

from __future__ import annotations

from database.sql_filters import (
    CampaignFilter,
    clip_col,
    normalize_company_fields,
    plz_conditions,
    unified_enrichment_update,
)


def test_plz_conditions_mix_exact_codes_and_patterns() -> None:
    sql, params = plz_conditions(["10115", "1%", "10___"], "c.plz", "%s")
    assert sql == "(c.plz IN (%s) OR c.plz LIKE %s OR c.plz LIKE %s)"
    assert params == ["10115", "1%", "10___"]


def test_geo_filters_combine_groups_with_and() -> None:
    sql, params = CampaignFilter.geo_filters(countries=["de"], city_tags=["%Berlin%"])
    assert sql == "c.country IN (%s) AND (LOWER(c.city) LIKE LOWER(%s))"
    assert params == ["DE", "%Berlin%"]
    assert CampaignFilter.geo_filters() == ("", [])


def test_clip_col_truncates_only_narrow_columns() -> None:
    assert clip_col("plz", "123456789012") == "1234567890"
    assert clip_col("name", "x" * 300) == "x" * 300
    assert clip_col("plz", None) is None


def test_unified_enrichment_update_fills_gaps_and_overwrites_ai_fields() -> None:
    sql, params = unified_enrichment_update(
        "https://example.de", {"industry_ai_category": "IT", "city": "Berlin", "plz": None}
    )
    assert sql == (
        "UPDATE companies SET industry_ai_category = %s, "
        "city = COALESCE(NULLIF(city, ''), %s) WHERE website = %s"
    )
    assert params == ["IT", "Berlin", "https://example.de"]
    assert unified_enrichment_update("https://example.de", {"unknown": 1}) is None


def test_normalize_company_fields_splits_the_ceo_name() -> None:
    company = {"ceo_name": "Erika Maria Muster", "ceo_gender": "Frau"}
    normalize_company_fields(company)
    assert (company["vorname"], company["nachname"], company["anrede"]) == (
        "Erika Maria", "Muster", "Frau",
    )
    assert company["titel"] == ""
