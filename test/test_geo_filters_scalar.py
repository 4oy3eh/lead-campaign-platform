#!/usr/bin/env python3
"""A geographic filter set in the enrichment tab must reach the SQL intact.

Regression: six loaders — CEO validation, CEO extraction,
CEO finding, email finding, industry enrichment, forms analysis — declare
country/plz_prefix/city as plain strings and passed them positionally into
CampaignFilter.geo_filters, which takes lists. Python iterated the strings
character by character, so country="DE" produced

    c.country IN (%s, %s)   with params ['D', 'E']

and matched nothing at all. With the empty default the condition was dropped
instead, so the filter was simply ignored. Both directions were wrong and both
were silent: the run reported success over zero companies.

Run:
    python -m pytest test/test_geo_filters_scalar.py -v
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest  # noqa: E402

pytest.importorskip("psycopg2")

from database.sql_filters import CampaignFilter  # noqa: E402

scalar = CampaignFilter.geo_filters_scalar


# ============================================================================
# Country: one placeholder, one parameter — never one per letter
# ============================================================================


def test_a_two_letter_country_is_one_parameter():
    cond, params = scalar(country="DE")
    assert params == ["DE"]
    # The defect produced two placeholders here, one per character.
    assert cond.count("%s") == 1
    assert "c.country IN (%s)" in cond


@pytest.mark.parametrize("code", ["DE", "AT", "CH", "NL"])
def test_every_country_code_stays_whole(code):
    _, params = scalar(country=code)
    assert params == [code]


def test_a_lowercase_code_is_normalised():
    _, params = scalar(country="de")
    assert params == ["DE"]


# ============================================================================
# PLZ prefix: a starts-with filter, as the loaders document it
# ============================================================================


def test_plz_prefix_becomes_a_starts_with_pattern():
    cond, params = scalar(plz_prefix="10")
    assert params == ["10%"]
    assert "LIKE" in cond and "c.plz" in cond


def test_a_full_plz_still_matches_itself():
    _, params = scalar(plz_prefix="10115")
    assert params == ["10115%"]


# ============================================================================
# City: a case-insensitive substring, as the loaders document it
# ============================================================================


def test_city_becomes_a_case_insensitive_substring():
    cond, params = scalar(city="Berlin")
    assert params == ["%Berlin%"]
    assert "LOWER(c.city) LIKE LOWER(%s)" in cond
    # The defect produced six placeholders here, one per character.
    assert cond.count("%s") == 1


def test_a_city_with_an_umlaut_is_not_split():
    _, params = scalar(city="München")
    assert params == ["%München%"]


# ============================================================================
# No filter, and all three at once
# ============================================================================


def test_no_filter_produces_no_condition():
    assert scalar() == ("", [])


@pytest.mark.parametrize("empty", ["", None])
def test_an_empty_value_is_not_a_filter(empty):
    assert scalar(country=empty or "", plz_prefix=empty or "", city=empty or "") == ("", [])


def test_the_three_filters_combine_with_and():
    cond, params = scalar(country="DE", plz_prefix="10", city="Berlin")
    assert params == ["DE", "10%", "%Berlin%"]
    assert cond.count(" AND ") == 2
    assert cond.count("%s") == 3


def test_one_filter_does_not_drag_in_the_others():
    cond, params = scalar(city="Hamburg")
    assert params == ["%Hamburg%"]
    assert "c.country" not in cond and "c.plz" not in cond


# ============================================================================
# The loaders call it the same way
# ============================================================================


def test_every_loader_uses_the_scalar_form():
    """No loader may call geo_filters with positional strings again."""
    import inspect

    import database.repositories.enrichment as enrichment

    source = inspect.getsource(enrichment)
    assert "geo_filters(country" not in source
    # Five since the forms-analysis loader, which nothing called, was deleted.
    assert source.count("geo_filters_scalar(country, plz_prefix, city)") == 5
