#!/usr/bin/env python3
"""Unit tests for crawl-result persistence.

Offline: the database is a stub recording what it was asked to do, and the
crawler is replaced so no test touches the network. The theme is degradation —
every failure in this layer has to cost a re-crawl and nothing more, because a
broken cache must turn a fast run into a slow one, never into a failed one.
"""
from __future__ import annotations

import os
import sys
from datetime import datetime, timedelta, timezone

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from enrichment.site_extractor import cache as cache_module  # noqa: E402
from enrichment.site_extractor.cache import (  # noqa: E402
    crawl_cached,
    from_json,
    is_stale,
    load,
    store,
    to_json,
)
from enrichment.site_extractor.models import (  # noqa: E402
    STATUS_DEAD,
    STATUS_OK,
    CompactSiteDoc,
    ExtractConfig,
)

DOC = CompactSiteDoc(
    website="brandts-elektro.example",
    final_url="https://www.brandts-elektro.example/",
    title="Brandts Elektrotechnik GmbH",
    meta_description="Photovoltaik und Ladeinfrastruktur in Musterstadt",
    jsonld_types=("Organization", "LocalBusiness"),
    home="Wir planen und installieren elektrotechnische Anlagen.",
    impressum="Brandts Elektrotechnik GmbH, HRB 12345 Musterstadt",
    leistungen="Photovoltaik, Wallboxen, Gebäudeautomation",
    ueber_uns="Meisterbetrieb seit 1982",
    headings=("Elektrotechnik für Gewerbe",),
    assembled_text="TITLE: Brandts Elektrotechnik GmbH",
    signal_score=420,
    fetch_method="http",
    pages_used=("https://www.brandts-elektro.example/", "…/impressum.html"),
    content_hash="a" * 64,
    status=STATUS_OK,
)


class FakeDB:
    """A PostgreSQL manager stand-in that records calls."""

    def __init__(self, row: dict | None = None, fail: str = "") -> None:
        """Store the row to serve and which method should blow up.

        Args:
            row: What ``get_site_crawl`` returns.
            fail: ``'read'``, ``'write'`` or "" for a healthy database.
        """
        self.row = row
        self.fail = fail
        self.written: list[dict] = []
        self.reads = 0

    @property
    def site_crawl(self):
        """This fake also plays the ``db.site_crawl`` repository."""
        return self

    def get_site_crawl(self, website: str) -> dict | None:
        self.reads += 1
        if self.fail == "read":
            raise RuntimeError("connection already closed")
        return self.row

    def upsert_site_crawl(self, row: dict) -> None:
        if self.fail == "write":
            raise RuntimeError("deadlock detected")
        self.written.append(row)


def cached_row(doc: CompactSiteDoc = DOC, age_days: int = 0) -> dict:
    """Build a database row for *doc* fetched *age_days* ago."""
    row = doc.to_row()
    row["compact_doc"] = to_json(doc)
    row["fetched_at"] = datetime.now(timezone.utc) - timedelta(days=age_days)
    return row


# ---------------------------------------------------------------------------
# Serialisation
# ---------------------------------------------------------------------------

def test_a_document_survives_a_round_trip_unchanged() -> None:
    assert from_json(to_json(DOC)) == DOC


def test_tuple_fields_come_back_as_tuples() -> None:
    """JSON has no tuples, and CompactSiteDoc is frozen and compared by value."""
    restored = from_json(to_json(DOC))

    assert isinstance(restored.jsonld_types, tuple)
    assert isinstance(restored.headings, tuple)
    assert isinstance(restored.pages_used, tuple)


def test_umlauts_are_stored_as_themselves() -> None:
    """Escaping them triples their size, one row per site across 1.2M rows."""
    payload = to_json(DOC)

    assert "Gebäudeautomation" in payload
    assert "\\u00e4" not in payload


@pytest.mark.parametrize("payload", ["", "   ", "{not json", "[]", "null", '{"a":1}'])
def test_an_unusable_payload_is_a_miss_not_a_crash(payload: str) -> None:
    assert from_json(payload) is None


def test_a_row_from_an_older_extractor_still_loads() -> None:
    """Unknown keys are dropped and missing ones default.

    A format change must not take down the caller that reads the old rows.
    """
    payload = '{"website":"x.de","title":"Alt","retired_field":42}'

    restored = from_json(payload)

    assert restored.website == "x.de"
    assert restored.title == "Alt"
    assert restored.leistungen == ""


def test_a_payload_of_the_wrong_shape_is_a_miss() -> None:
    assert from_json('{"website":{"nested":"object"}}') is not None  # tolerated
    assert from_json('"just a string"') is None


# ---------------------------------------------------------------------------
# Staleness
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("age_days,ttl,expected", [
    (0, 30, False),
    (29, 30, False),
    (31, 30, True),
    (0, 0, True),
    (0, -1, True),
])
def test_is_stale_by_age(age_days: int, ttl: int, expected: bool) -> None:
    stamp = datetime.now(timezone.utc) - timedelta(days=age_days)

    assert is_stale(stamp, ttl) is expected


def test_a_naive_timestamp_does_not_raise() -> None:
    """TIMESTAMPTZ returns aware values, but a hand-applied schema may not."""
    assert is_stale(datetime.now(), 30) is False


def test_an_iso_string_is_understood() -> None:
    assert is_stale(datetime.now(timezone.utc).isoformat(), 30) is False


@pytest.mark.parametrize("value", [None, "", "not a date", 12345])
def test_an_unreadable_timestamp_counts_as_stale(value: object) -> None:
    """Re-crawling costs a fetch; trusting a row of unknown age costs the truth."""
    assert is_stale(value, 30) is True


# ---------------------------------------------------------------------------
# load
# ---------------------------------------------------------------------------

def test_a_fresh_row_is_served() -> None:
    assert load(FakeDB(cached_row()), "brandts-elektro.example") == DOC


def test_an_uncrawled_site_is_a_miss() -> None:
    assert load(FakeDB(None), "brandts-elektro.example") is None


def test_an_expired_row_is_a_miss() -> None:
    db = FakeDB(cached_row(age_days=40))

    assert load(db, "brandts-elektro.example", ExtractConfig(cache_ttl_days=30)) is None


def test_a_database_error_degrades_to_a_miss() -> None:
    """A broken cache must make the run slow, not failed."""
    assert load(FakeDB(fail="read"), "brandts-elektro.example") is None


# ---------------------------------------------------------------------------
# store
# ---------------------------------------------------------------------------

def test_storing_writes_the_scalar_columns_and_the_document() -> None:
    db = FakeDB()

    assert store(db, DOC) is True
    row = db.written[0]
    assert row["website"] == "brandts-elektro.example"
    assert row["status"] == STATUS_OK
    assert row["signal_score"] == 420
    assert from_json(row["compact_doc"]) == DOC


def test_a_dead_site_is_stored_too() -> None:
    """Otherwise every unreachable domain is re-crawled on every run."""
    db = FakeDB()
    dead = CompactSiteDoc(website="weg.de", status=STATUS_DEAD,
                          fetch_method="http:connection")

    assert store(db, dead) is True
    assert db.written[0]["status"] == STATUS_DEAD


def test_a_failed_write_is_reported_not_raised() -> None:
    """The document in hand is still usable; the cost is one re-crawl later."""
    assert store(FakeDB(fail="write"), DOC) is False


# ---------------------------------------------------------------------------
# crawl_cached
# ---------------------------------------------------------------------------

def test_a_cache_hit_does_not_crawl(monkeypatch) -> None:
    def fail(*_args, **_kwargs):
        raise AssertionError("a cached site must not be crawled")

    monkeypatch.setattr(cache_module, "crawl", fail)
    db = FakeDB(cached_row())

    assert crawl_cached(db, "brandts-elektro.example") == DOC
    assert db.written == []


def test_a_miss_crawls_and_stores(monkeypatch) -> None:
    monkeypatch.setattr(cache_module, "crawl", lambda website, config: DOC)
    db = FakeDB(None)

    doc = crawl_cached(db, "brandts-elektro.example")

    assert doc == DOC
    assert db.written[0]["website"] == "brandts-elektro.example"


def test_force_skips_the_read_but_still_writes(monkeypatch) -> None:
    monkeypatch.setattr(cache_module, "crawl", lambda website, config: DOC)
    db = FakeDB(cached_row())

    crawl_cached(db, "brandts-elektro.example", force=True)

    assert db.reads == 0
    assert len(db.written) == 1


def test_a_crawl_is_returned_even_when_caching_fails(monkeypatch) -> None:
    monkeypatch.setattr(cache_module, "crawl", lambda website, config: DOC)

    assert crawl_cached(FakeDB(None, fail="write"), "brandts-elektro.example") == DOC
