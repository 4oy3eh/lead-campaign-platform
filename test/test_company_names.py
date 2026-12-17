#!/usr/bin/env python3
"""Unit tests for the Impressum-derived company-name decision.

Every case below is a real one measured against the live database or produced
by running the model over the actual page — see the module docstring of
``enrichment/company_name.py``.
"""
from __future__ import annotations

import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from enrichment.company_name import (  # noqa: E402
    decide_company_name,
    has_legal_form,
    is_junk_name,
    is_name_upgrade,
    normalize_company_name,
    parse_name_candidate,
    website_variants,
)
from enrichment.result_mapping import impressum_to_result  # noqa: E402


# ---------------------------------------------------------------------------
# normalize_company_name
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("raw,expected", [
    ("  Autohaus Lindemeyer GmbH  ", "Autohaus Lindemeyer GmbH"),
    ("Lindemeyer GmbH\nAm Beispielhof 7\n12345 Musterstadt", "Lindemeyer GmbH"),
    ("Firma   mit    viel   Abstand", "Firma mit viel Abstand"),
    ("Muster GmbH,", "Muster GmbH"),
    ("", ""),
    (None, ""),
    (42, ""),
    ({"name": "x"}, ""),
])
def test_normalize_company_name(raw, expected):
    assert normalize_company_name(raw) == expected


# ---------------------------------------------------------------------------
# has_legal_form
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("name", [
    "Lindemeyer GmbH", "Waldner Holding SE & Co. KG", "2mag AG",
    "Kartonagenfabrik Eduard Pfeiffer e.K.", "Sportverein e.V.",
    "Beispiel UG", "Klingele Paper & Packaging SE & Co. KG",
    "Example Ltd", "Voorbeeld B.V.", "Schloz Wöllenstein GmbH & Co. KG",
])
def test_has_legal_form_positive(name):
    assert has_legal_form(name)


@pytest.mark.parametrize("name", [
    "Mercedes-Benz", "EDEKA", "Autohaus Lindemeyer", "Allianz", "Rossmann", "",
])
def test_has_legal_form_negative(name):
    assert not has_legal_form(name)


# ---------------------------------------------------------------------------
# is_junk_name — the Rossmann "Client Challenge" class
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("name", [
    "Client Challenge",           # measured on rossmann.de
    "Just a moment...",
    "Attention Required! | Cloudflare",
    "Access Denied",
    "Zugriff verweigert",
    "403 Forbidden",
    "Impressum", "Startseite", "Kontakt", "Willkommen",
    "unavailable", "n/a", "Musterfirma",
    "https://www.example.de", "info@example.de",
    "12345", "----", "",
])
def test_is_junk_name(name):
    assert is_junk_name(name)


@pytest.mark.parametrize("name", [
    "Lindemeyer GmbH", "Autohaus Lindemeyer", "Mercedes-Benz", "2mag AG",
])
def test_is_junk_name_accepts_real_names(name):
    assert not is_junk_name(name)


# ---------------------------------------------------------------------------
# is_name_upgrade — the agreed replacement rule
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("current,proposed,expected", [
    # The case this feature exists for.
    ("Mercedes-Benz", "Lindemeyer GmbH", True),
    ("EDEKA", "Musterhandel GmbH", True),
    # Already a proper company name — the model must not trim it.
    ("Autohaus Lindemeyer GmbH", "Lindemeyer GmbH", False),
    ("MEDITE Medical GmbH", "MEDITE Medical GmbH", False),
    ("Waldner Holding SE & Co. KG", "Waldner GmbH", False),
    # Candidate is no better than what we have.
    ("Mercedes-Benz", "Autohaus Lindemeyer", False),
    ("Mercedes-Benz", "Client Challenge", False),
    ("Mercedes-Benz", "", False),
    # Identical values never count as an upgrade.
    ("Lindemeyer GmbH", "Lindemeyer GmbH", False),
    ("lindemeyer gmbh", "Lindemeyer GmbH", False),
])
def test_is_name_upgrade(current, proposed, expected):
    assert is_name_upgrade(current, proposed) is expected


# ---------------------------------------------------------------------------
# decide_company_name — full gate chain
# ---------------------------------------------------------------------------

def test_decide_accepts_the_autohaus_case():
    decision = decide_company_name(
        "Lindemeyer GmbH",
        current_name="Mercedes-Benz",
        website="http://www.autohaus-lindemeyer.example/",
        impressum_url="https://www.autohaus-lindemeyer.example/impressum",
        final_url="http://www.autohaus-lindemeyer.example/",
    )
    assert decision.accept
    assert decision.name == "Lindemeyer GmbH"
    assert decision.reason.startswith("ok:")


def test_decide_rejects_bot_wall_title():
    decision = decide_company_name(
        "Client Challenge", current_name="Rossmann",
        website="https://www.rossmann.de",
    )
    assert not decision.accept
    assert decision.reason == "junk"


def test_decide_rejects_impressum_on_another_domain():
    """A local site linking to its franchisor's Impressum must not rename it."""
    decision = decide_company_name(
        "EDEKA ZENTRALE Stiftung & Co. KG",
        current_name="EDEKA",
        website="https://www.edeka-mueller.de",
        impressum_url="https://www.edeka.de/impressum",
        final_url="https://www.edeka-mueller.de",
    )
    assert not decision.accept
    assert decision.reason == "impressum_offsite"


def test_decide_rejects_when_postcodes_disagree():
    decision = decide_company_name(
        "EDEKA ZENTRALE Stiftung & Co. KG",
        current_name="EDEKA",
        website="https://www.edeka.de",
        impressum_url="https://www.edeka.de/impressum",
        final_url="https://www.edeka.de",
        company_plz="45127", impressum_plz="22297",
    )
    assert not decision.accept
    assert decision.reason == "plz_mismatch"


def test_decide_rejects_branch_flag():
    decision = decide_company_name(
        "Allianz SE", current_name="Allianz",
        website="https://vertretung.allianz.de",
        impressum_url="https://vertretung.allianz.de/impressum",
        final_url="https://vertretung.allianz.de",
        is_branch=True,
    )
    assert not decision.accept
    assert decision.reason == "branch_entity"


def test_decide_rejects_after_cross_domain_redirect():
    decision = decide_company_name(
        "Fremd GmbH", current_name="Mercedes-Benz",
        website="http://www.autohaus-lindemeyer.example/",
        cross_domain=True,
    )
    assert not decision.accept
    assert decision.reason == "redirect_offsite"


def test_decide_leaves_a_good_name_alone():
    decision = decide_company_name(
        "Lindemeyer GmbH", current_name="Autohaus Lindemeyer GmbH",
        website="http://www.autohaus-lindemeyer.example/",
        impressum_url="http://www.autohaus-lindemeyer.example/impressum",
        final_url="http://www.autohaus-lindemeyer.example/",
    )
    assert not decision.accept
    assert decision.reason == "no_upgrade"


@pytest.mark.parametrize("candidate,reason", [
    ("", "empty"), ("   ", "empty"), ("ab", "too_short"), ("x" * 130, "too_long"),
])
def test_decide_rejects_unusable_lengths(candidate, reason):
    decision = decide_company_name(candidate, current_name="Mercedes-Benz")
    assert not decision.accept
    assert decision.reason == reason


def test_decide_matching_postcodes_do_not_block():
    decision = decide_company_name(
        "Lindemeyer GmbH", current_name="Mercedes-Benz",
        website="http://www.autohaus-lindemeyer.example/",
        impressum_url="http://www.autohaus-lindemeyer.example/impressum",
        final_url="http://www.autohaus-lindemeyer.example/",
        company_plz="58135", impressum_plz="58135",
    )
    assert decision.accept


# ---------------------------------------------------------------------------
# website_variants
# ---------------------------------------------------------------------------

def test_website_variants_cover_the_common_spellings():
    variants = website_variants("http://www.autohaus-lindemeyer.example/")
    for expected in (
        "http://autohaus-lindemeyer.example", "https://autohaus-lindemeyer.example",
        "http://www.autohaus-lindemeyer.example/", "https://www.autohaus-lindemeyer.example/",
    ):
        assert expected in variants


def test_website_variants_keeps_the_original_string():
    original = "https://www.autohaus-lindemeyer.example/ueber-uns/standorte/musterstadt/"
    assert original in website_variants(original)


def test_website_variants_of_nothing():
    assert website_variants("") == []


# ---------------------------------------------------------------------------
# parse_name_candidate
# ---------------------------------------------------------------------------

def test_parse_name_candidate():
    assert parse_name_candidate(
        {"company_name": "Lindemeyer GmbH", "company_name_is_branch": False}
    ) == ("Lindemeyer GmbH", False)
    assert parse_name_candidate({"company_name_is_branch": True}) == (None, True)
    assert parse_name_candidate({}) == (None, False)
    assert parse_name_candidate(None) == (None, False)


# ---------------------------------------------------------------------------
# Architectural guard
# ---------------------------------------------------------------------------

def test_company_name_never_leaks_into_the_broadcast_update():
    """The name must not reach ``update_company_unified_enrichment``.

    That method ends in ``UPDATE companies SET … WHERE website = %s``, so every
    column it writes is applied to *every* row sharing the site — 1 532 rows for
    rossmann.de. ``impressum_to_result`` feeds it, so its output must stay a
    strict allowlist that cannot carry a name.
    """
    result, _flags = impressum_to_result(
        {
            "found": True, "confidence": 1.0,
            "ceo_name": "Frank Döhring", "ceo_gender": "Herr",
            "email": "info@autohaus-lindemeyer.example",
            "company_name": "Lindemeyer GmbH",
            "company_name_is_branch": False,
        },
        0.7,
    )
    assert set(result) <= {
        "ceo_name", "ceo_gender", "email", "address", "plz", "city", "country",
    }
    assert "company_name" not in result
