#!/usr/bin/env python3
"""Integration tests for the unified-enricher recheck cooldown (PostgreSQL).

Covers: mark_unified_checked() and the recheck_days condition in
get_companies_for_unified_enrichment. Runs on the app's full schema (the
``pg_app_db`` fixture) and is skipped without a server.

Run:
    python -m pytest test/test_unified_recheck.py -v
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest  # noqa: E402


@pytest.fixture
def db(pg_app_db):
    return pg_app_db


def _insert(db, name, website, *, email=None, ceo=None, industry=None, days_ago=None):
    """Insert a company; *days_ago* is when it was last checked, or None."""
    with db.conn.cursor() as cur:
        cur.execute(
            "INSERT INTO companies (name, website, email, ceo_name, "
            "industry_ai_category, unified_checked_at) "
            "VALUES (%s, %s, %s, %s, %s, NOW() - make_interval(days => %s))",
            (name, website, email, ceo, industry, days_ago),
        )
    db.conn.commit()


def _websites(rows):
    return sorted(r["website"] for r in rows)


def test_missing_fields_and_cooldown(db):
    # A: everything missing, never checked → always included
    _insert(db, "A", "a.de")
    # B: fully enriched → excluded regardless of cooldown
    _insert(db, "B", "b.de", email="i@b.de", ceo="Max Wolf", industry="Handwerk")
    # C: email missing but checked just now → excluded by cooldown
    _insert(db, "C", "c.de", ceo="Eva Roth", industry="IT", days_ago=1)
    # D: email missing, checked 200 days ago → cooldown expired, included
    _insert(db, "D", "d.de", ceo="Jan Fuchs", industry="IT", days_ago=200)

    rows = db.enrichment.get_companies_for_unified_enrichment(recheck_days=120)
    assert _websites(rows) == ["a.de", "d.de"]


def test_recheck_zero_disables_cooldown(db):
    _insert(db, "C", "c.de", days_ago=1)
    rows = db.enrichment.get_companies_for_unified_enrichment(recheck_days=0)
    assert _websites(rows) == ["c.de"]


def test_overwrite_ignores_cooldown_and_fields(db):
    _insert(db, "B", "b.de", email="i@b.de", ceo="Max Wolf", industry="Handwerk")
    _insert(db, "C", "c.de", days_ago=1)
    rows = db.enrichment.get_companies_for_unified_enrichment(overwrite=True, recheck_days=120)
    assert _websites(rows) == ["b.de", "c.de"]


def test_plz_filter_supports_wildcards(db):
    with db.conn.cursor() as cur:
        cur.execute(
            "INSERT INTO companies (name, website, plz) VALUES "
            "('B1', 'b1.de', '10115'), ('B2', 'b2.de', '14467'), "
            "('H', 'h.de', '20095'), ('M', 'm.de', '80331')"
        )
    db.conn.commit()

    # Prefix pattern: all of Berlin/Brandenburg (PLZ 1xxxx)
    rows = db.enrichment.get_companies_for_unified_enrichment(filter_plz_list=["1%"])
    assert _websites(rows) == ["b1.de", "b2.de"]

    # Mixed exact + pattern
    rows = db.enrichment.get_companies_for_unified_enrichment(filter_plz_list=["80331", "2%"])
    assert _websites(rows) == ["h.de", "m.de"]

    # _ single-char wildcard (UI converts * → _): 10___ matches 10115 only
    rows = db.enrichment.get_companies_for_unified_enrichment(filter_plz_list=["10___"])
    assert _websites(rows) == ["b1.de"]


def test_mark_unified_checked_stamps_all_siblings(db):
    _insert(db, "A1", "a.de")
    _insert(db, "A2", "a.de")  # same website — sibling row
    _insert(db, "E", "e.de")

    assert db.enrichment.mark_unified_checked("a.de") == 2

    rows = db.enrichment.get_companies_for_unified_enrichment(recheck_days=120)
    assert _websites(rows) == ["e.de"]

    # Without cooldown the marked company is selectable again
    rows = db.enrichment.get_companies_for_unified_enrichment(recheck_days=0)
    assert _websites(rows) == ["a.de", "e.de"]
