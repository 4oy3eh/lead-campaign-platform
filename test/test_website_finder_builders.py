"""The website finder accepts a firm's site on a website builder.

Small firms often have their only site at ``firma.jimdofree.com``,
``*.wixsite.com``, ``*.wordpress.com`` or ``*.blogspot.com``. Those four
builders are on discovery's denylist, where they stay: discovery looks for
suppliers' own domains. The website finder alone accepts a firm's subdomain on
them; the builder's own homepage, directories and aggregators stay refused.
URLs are synthetic.
"""

from __future__ import annotations

import pytest

from discovery.candidate_filter import FilterStats, STATUS_DENYLISTED, is_denylisted, prefilter
from workers.enrichment_worker import website_from_answer

BUILDER_SITES = [
    "https://musterbau.jimdofree.com",
    "https://musterbau.wixsite.com/meinefirma",
    "https://musterbau.wordpress.com",
    "https://musterbau.blogspot.com/",
    "https://www.musterbau.jimdofree.com",
]


@pytest.mark.parametrize("url", BUILDER_SITES)
def test_a_firm_site_on_a_builder_is_accepted(url: str):
    assert website_from_answer(url) == url


@pytest.mark.parametrize("url", [
    "https://www.jimdofree.com", "https://wixsite.com", "https://wordpress.com/",
])
def test_the_builders_own_homepage_is_no_firm_site(url: str):
    assert website_from_answer(url) is None


@pytest.mark.parametrize("url", [
    "https://www.northdata.de/Musterbau%20GmbH,%20Musterstadt",
    "https://www.gelbeseiten.de/gsbiz/1234",
    "https://musterbau.northdata.de",
])
def test_directories_stay_refused(url: str):
    assert website_from_answer(url) is None


def test_the_allowed_builders_are_exactly_the_builders_on_the_denylist():
    from workers.enrichment_worker import WEBSITE_BUILDERS

    assert WEBSITE_BUILDERS == {"jimdofree.com", "wixsite.com", "wordpress.com",
                                "blogspot.com"}
    assert all(is_denylisted(domain) for domain in WEBSITE_BUILDERS)


@pytest.mark.parametrize("url", BUILDER_SITES)
def test_discovery_still_refuses_builder_sites(url: str):
    stats = FilterStats()
    [candidate] = prefilter([{"name": "Musterbau", "url": url}], set(), stats)
    assert candidate.status == STATUS_DENYLISTED
    assert stats.denylisted == 1
