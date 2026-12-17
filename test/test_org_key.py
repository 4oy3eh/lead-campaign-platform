#!/usr/bin/env python3
"""Unit tests for organisation-identity dedup keys.

Every case below is taken from the real Verband export the feature was
designed against, so a regression here means a regression on production data.
"""
from __future__ import annotations

import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from shared.org_key import (  # noqa: E402
    email_domain,
    hostname,
    name_core,
    registered_domain,
    word_prefix,
)


# ---------------------------------------------------------------------------
# hostname / registered_domain
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("raw,expected", [
    ("https://www.jugendverband.example/", "jugendverband.example"),
    ("http://berlin.jugendverband.example", "berlin.jugendverband.example"),
    ("industrieverband.example", "industrieverband.example"),
    ("https://www.kammer.example/darmstadt/", "kammer.example"),
    ("", ""),
])
def test_hostname(raw: str, expected: str) -> None:
    assert hostname(raw) == expected


@pytest.mark.parametrize("raw,expected", [
    # The per-Bundesland subdomains several Verbände use are one organisation.
    ("https://berlin.jugendverband.example", "jugendverband.example"),
    ("https://saarland.jugendverband.example", "jugendverband.example"),
    ("http://www.jugendverband.example/", "jugendverband.example"),
    ("https://nrw.radverband.example", "radverband.example"),
    # Different TLDs stay distinct; name_core is what reunites industrieverband.example/.test.
    ("https://industrieverband.example", "industrieverband.example"),
    ("https://industrieverband.test", "industrieverband.test"),
    ("", ""),
    ("not a url", ""),
])
def test_registered_domain(raw: str, expected: str) -> None:
    assert registered_domain(raw) == expected


@pytest.mark.parametrize("raw", [
    "https://verein.wordpress.com",   # the shape of real rows in the production export
    "https://foo.jimdofree.com",
    "https://sites.google.com/view/x",
    "https://bar.wixsite.com/verband",
])
def test_registered_domain_rejects_shared_hosts(raw: str) -> None:
    """Two Verbände on one free host are not one organisation."""
    assert registered_domain(raw) == ""


def test_registered_domain_handles_two_label_suffix() -> None:
    assert registered_domain("https://www.example.co.uk") == "example.co.uk"


# ---------------------------------------------------------------------------
# email_domain
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("raw,expected", [
    ("info@berufsverband.example", "berufsverband.example"),
    ("service@handelskammer-musterstadt.example", "handelskammer-musterstadt.example"),
    ("INFO@VERSICHERER.EXAMPLE", "versicherer.example"),
    ("", ""),
    ("malformed", ""),
    ("no@tld", ""),
])
def test_email_domain(raw: str, expected: str) -> None:
    assert email_domain(raw) == expected


@pytest.mark.parametrize("raw", [
    "vorstand.beispielverein@t-online.de",   # 59 unrelated rows in the production export
    "info.beispiel@web.de",            # 19 more
    "max.muster@gmail.com",
    "erika.muster@gmx.de",
])
def test_email_domain_rejects_freemail(raw: str) -> None:
    """Freemail must never group organisations — it would drop real leads."""
    assert email_domain(raw) == ""


# ---------------------------------------------------------------------------
# name_core — the reason this module exists
# ---------------------------------------------------------------------------

def test_name_core_separates_same_prefix_different_organisation() -> None:
    """The failure mode a first-N-words rule cannot avoid.

    Grouping the production export by the first three words puts 205 unrelated
    medical societies in one group. These must stay distinct.
    """
    cores = {
        name_core("Deutsche Gesellschaft für Musterkunde e.V."),
        name_core("Deutsche Gesellschaft für Beispielkunde e.V."),
        name_core("Deutsche Gesellschaft für Probekunde e.V. (DGP)"),
        name_core("Deutsche Gesellschaft für Platzhalterstudien e.V."),
    }
    assert len(cores) == 4
    assert "" not in cores


def test_name_core_unites_branches_of_one_organisation() -> None:
    """Zentrale and branches collapse regardless of which marker is used."""
    names = [
        "Deutsches Grünes Hilfswerk (DGH) - Landesverband Brandenburg e.V.",
        "Deutsches Grünes Hilfswerk (DGH) - Landesverband Hamburg e.V.",
        "Deutsches Grünes Hilfswerk (DGH) - Kreisverband Segeberg e.V.",
        "Deutsches Grünes Hilfswerk (DGH) - Landesverband Badisches Grünes Hilfswerk e.V.",
    ]
    assert len({name_core(n) for n in names}) == 1
    assert name_core(names[0]) == "deutsches grünes hilfswerk"


def test_name_core_strips_region_without_marker() -> None:
    """Siblings that differ only by Bundesland still collapse."""
    assert name_core("Verband der Immobilienverwalter Bayern e.V.") == \
           name_core("Verband der Immobilienverwalter Sachsen-Anhalt e.V.")


def test_name_core_keeps_leading_marker() -> None:
    """A marker at position 0 names the organisation; cutting there loses the group."""
    left = name_core("Landesverband der Bäcker Bayern")
    assert left == name_core("Landesverband der Bäcker Hessen")
    assert left != ""


@pytest.mark.parametrize("raw", [
    "",
    "Verband e.V.",       # too generic to group on
    "Bund",
    "e.V.",
])
def test_name_core_refuses_generic_keys(raw: str) -> None:
    assert name_core(raw) == ""


# ---------------------------------------------------------------------------
# word_prefix — review-dialog only, documents the behaviour we gate
# ---------------------------------------------------------------------------

def test_word_prefix_collides_on_unrelated_organisations() -> None:
    """Documents exactly why this key is never applied automatically."""
    assert word_prefix("Deutsche Gesellschaft für Musterkunde e.V.", 3) == \
           word_prefix("Deutsche Gesellschaft für Beispielkunde e.V.", 3)


def test_word_prefix_too_few_words() -> None:
    assert word_prefix("Verband Bayern", 5) == ""
    assert word_prefix("", 3) == ""
