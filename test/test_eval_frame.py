#!/usr/bin/env python3
"""Unit tests for the sampling frame — which sites are worth reading.

Offline: the company facts are built by hand, because the two rules under test
are judgement calls about what a lead is, and both of them delete documents. A
rule that deletes has to be tested on the case where it deletes the wrong thing.
"""

from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from enrichment.site_extractor.models import CompactSiteDoc  # noqa: E402
from eval.frame import SiteFacts, apply, host_of, keep  # noqa: E402


def test_host_is_normalised_the_way_the_sql_normalises_it():
    """Both sides of the chain comparison must agree on what a host is."""
    assert host_of("https://www.rossmann.de/de/filialen/thueringen") == "rossmann.de"
    assert host_of("http://Brandts-Elektro.EXAMPLE/") == "brandts-elektro.example"
    assert host_of("brandts-elektro.example") == "brandts-elektro.example"
    assert host_of("") == ""


def test_a_site_with_one_live_company_survives_the_legacy_flag():
    """The flag is per company; a shared site keeps its unflagged lead."""
    partly = SiteFacts(companies=3, excluded=2, host_companies=3)
    assert keep(partly, exclude_legacy=True) is True
    assert keep(SiteFacts(companies=3, excluded=3), exclude_legacy=True) is False


def test_the_legacy_flag_does_nothing_unless_it_is_asked_for():
    """It is legacy and noisy, so it is never on by default."""
    assert keep(SiteFacts(companies=1, excluded=1)) is True


def test_a_site_nobody_knows_about_is_kept():
    """Absence of evidence about a site is not evidence that it is junk."""
    assert keep(SiteFacts(), exclude_legacy=True, max_host_companies=5) is True


def test_chain_hosts_are_dropped_and_ordinary_ones_are_not():
    """1,914 companies on one host is a franchise directory, not a lead."""
    chain = SiteFacts(companies=1, excluded=0, host_companies=1914)
    florist = SiteFacts(companies=1, excluded=0, host_companies=1)
    assert keep(chain, max_host_companies=5) is False
    assert keep(florist, max_host_companies=5) is True
    assert keep(chain) is True


def test_apply_counts_each_reason_separately():
    """A report has to say which rule cost how many documents."""
    docs = [
        CompactSiteDoc(website="florist.de"),
        CompactSiteDoc(website="rossmann.de/filiale"),
        CompactSiteDoc(website="dupe.de"),
        CompactSiteDoc(website="unknown.de"),
    ]
    facts = {
        "florist.de": SiteFacts(1, 0, 1),
        "rossmann.de/filiale": SiteFacts(1, 0, 1914),
        "dupe.de": SiteFacts(2, 2, 2),
    }
    kept, dropped = apply(docs, facts, exclude_legacy=True, max_host_companies=5)
    assert [doc.website for doc in kept] == ["florist.de", "unknown.de"]
    assert dropped == {"legacy_excluded": 1, "chain_host": 1}
