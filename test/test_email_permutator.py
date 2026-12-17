#!/usr/bin/env python3
"""Unit tests for enrichment.email_permutator (pure logic, no network).

Run:
    python -m pytest test/test_email_permutator.py -v
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest  # noqa: E402

from enrichment.email_permutator import (  # noqa: E402
    candidates_for_company,
    generate_candidates,
    split_ceo_name,
)


# ─── split_ceo_name ───────────────────────────────────────────────────────────

@pytest.mark.parametrize(
    "name,expected",
    [
        ("Hans Müller", ("hans", "mueller")),
        ("  Anna   Schmidt  ", ("anna", "schmidt")),  # extra whitespace
        ("José Weiß", ("jose", "weiss")),             # accent + eszett
        ("Greta Sommer-Beispiel", ("greta", "sommer-beispiel")),  # hyphen kept
    ],
)
def test_split_two_words(name, expected):
    assert split_ceo_name(name) == expected


@pytest.mark.parametrize(
    "name",
    [
        None,
        "",
        "   ",
        "Madonna",                      # single word
        "Hans Peter Müller",            # three words → ambiguous, reject
        "Karl von Habsburg Lothringen",  # four words
    ],
)
def test_split_rejects_non_two_word(name):
    assert split_ceo_name(name) is None


def test_split_rejects_when_fragment_empty_after_clean():
    # Two "words" but one cleans to nothing usable.
    assert split_ceo_name("123 456") is None


# ─── generate_candidates ──────────────────────────────────────────────────────

def test_candidate_order_and_format():
    result = generate_candidates("hans", "mueller", "firma.de")
    assert result == [
        "hans.mueller@firma.de",
        "h.mueller@firma.de",
        "hmueller@firma.de",
        "hansmueller@firma.de",
        "mueller.hans@firma.de",
        "mueller@firma.de",
        "hans@firma.de",
    ]


def test_hyphenated_surname_prefers_pre_hyphen_part():
    # Pre-hyphen component ("sommer") is the primary surname; full hyphenated
    # and collapsed forms appear only as lower-priority fallbacks.
    result = generate_candidates("greta", "sommer-beispiel", "muster-coaching.example")
    assert result[0] == "greta.sommer@muster-coaching.example"
    assert result.index("greta.sommer@muster-coaching.example") < result.index(
        "greta.sommer-beispiel@muster-coaching.example"
    )
    assert "sommer-beispiel@muster-coaching.example" in result
    assert "sommerbeispiel@muster-coaching.example" in result


def test_domain_normalised():
    # Leading @ and uppercase are normalised away.
    result = generate_candidates("anna", "schmidt", "@FIRMA.DE")
    assert result[0] == "anna.schmidt@firma.de"


def test_missing_inputs_return_empty():
    assert generate_candidates("", "mueller", "firma.de") == []
    assert generate_candidates("hans", "", "firma.de") == []
    assert generate_candidates("hans", "mueller", "") == []


def test_no_duplicate_candidates():
    result = generate_candidates("hans", "mueller", "firma.de")
    assert len(result) == len(set(result))


# ─── candidates_for_company ───────────────────────────────────────────────────

def test_company_wrapper_eligible():
    result = candidates_for_company("Hans Müller", "firma.de")
    assert result[0] == "hans.mueller@firma.de"


def test_company_wrapper_ineligible_three_words():
    assert candidates_for_company("Hans Peter Müller", "firma.de") == []


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-v"]))
