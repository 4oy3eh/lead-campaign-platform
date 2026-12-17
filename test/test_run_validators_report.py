#!/usr/bin/env python3
"""The validator CLI must not call an unchecked company "passed".

A code-audit finding (2026-09-26) and its correction. The audit reported
that three of four validators "can never flag anything" because the CLI branches
on ValidationResult.exclude, which base_validator documents as "Unused — kept
for backward compatibility only". The premise is right; the implied fix is not.

Only JunkWebsiteValidator sets exclude, and only its verdict may write
junk_website — the flag means "this domain is not the company's own mailbox".
The other three report different facts:

    WebsitePresenceValidator  valid=False  →  the company has no website
    CountryValidator          valid=False  →  the country is not DE (and is tagged)
    GermanyValidator          never excludes, only confirms DE

Branching the junk_website write on `not result.valid` would therefore flag
every website-less and every foreign company as a junk website — two facts that
each have their own column. The real defect was the report: those companies were
counted as "passed", claiming they had been checked and were fine.

Run:
    python -m pytest test/test_run_validators_report.py -v
"""

import logging
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest  # noqa: E402

from enrichment.run_validators import run  # noqa: E402

JUNK = {"id": 1, "name": "Junk", "plz": "10115", "city": "Berlin",
        "website": "https://www.tripadvisor.de/Restaurant_Review-x"}
NO_SITE = {"id": 2, "name": "NoSite", "plz": "10115", "city": "Berlin", "website": ""}
FOREIGN = {"id": 3, "name": "Foreign", "plz": "75001", "city": "Paris",
           "website": "https://firma.fr"}
GOOD = {"id": 4, "name": "Good", "plz": "10115", "city": "Berlin",
        "website": "https://schreinerei-mueller.de"}


class _FakeDB:
    """Records what the run would write."""

    def __init__(self, companies):
        self._companies = companies
        self.junk_flagged: list[int] = []
        self.countries: list[tuple[int, str]] = []

    @property
    def enrichment(self):
        """This fake also plays the ``db.enrichment`` repository."""
        return self

    def get_companies_for_validation(self, limit):
        return [dict(c) for c in self._companies]

    def set_company_junk_website(self, company_id):
        self.junk_flagged.append(company_id)

    def set_company_country(self, company_id, country):
        self.countries.append((company_id, country))


def _run(companies, dry_run=False, caplog=None):
    db = _FakeDB(companies)
    if caplog is not None:
        caplog.set_level(logging.INFO, logger="enrichment.run_validators")
    run(db, limit=0, dry_run=dry_run)
    return db


def _summary(caplog) -> str:
    lines = [r.message for r in caplog.records if r.message.startswith("Done.")]
    assert lines, "no summary line was logged"
    return lines[0]


# ============================================================================
# Only a junk website gets the junk flag
# ============================================================================


def test_a_junk_domain_is_flagged():
    db = _run([JUNK])
    assert db.junk_flagged == [1]


@pytest.mark.parametrize("company", [NO_SITE, FOREIGN, GOOD])
def test_nothing_else_is_ever_flagged_as_junk(company):
    """A missing website and a foreign country are not junk websites."""
    db = _run([company])
    assert db.junk_flagged == []


def test_a_full_batch_flags_only_the_junk_one():
    db = _run([JUNK, NO_SITE, FOREIGN, GOOD])
    assert db.junk_flagged == [1]


# ============================================================================
# The report counts them honestly
# ============================================================================


def test_a_website_less_company_is_not_counted_as_passed(caplog):
    _run([NO_SITE], caplog=caplog)
    summary = _summary(caplog)
    assert "passed=0" in summary
    assert "unfit=1" in summary


def test_a_foreign_company_is_not_counted_as_passed(caplog):
    _run([FOREIGN], caplog=caplog)
    summary = _summary(caplog)
    assert "passed=0" in summary
    assert "unfit=1" in summary


def test_a_clean_company_is_counted_as_passed(caplog):
    _run([GOOD], caplog=caplog)
    summary = _summary(caplog)
    assert "passed=1" in summary
    assert "unfit=0" in summary


def test_the_batch_adds_up(caplog):
    _run([JUNK, NO_SITE, FOREIGN, GOOD], caplog=caplog)
    summary = _summary(caplog)
    assert "excluded=1" in summary
    assert "unfit=2" in summary
    assert "passed=1" in summary


def test_the_unfit_breakdown_names_the_validator(caplog):
    _run([NO_SITE, FOREIGN], caplog=caplog)
    breakdown = [r.message for r in caplog.records if "unfit by validator" in r.message]
    assert breakdown, "the unfit breakdown was not logged"
    assert "WebsitePresenceValidator:1" in breakdown[0]
    assert "CountryValidator:1" in breakdown[0]


# ============================================================================
# Country tagging is untouched, and dry-run writes nothing
# ============================================================================


def test_a_foreign_country_is_still_tagged():
    db = _run([FOREIGN])
    assert (3, "FR") in db.countries


def test_dry_run_writes_nothing():
    db = _run([JUNK, NO_SITE, FOREIGN, GOOD], dry_run=True)
    assert db.junk_flagged == []
    assert db.countries == []
