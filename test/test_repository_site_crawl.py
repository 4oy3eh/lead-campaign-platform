"""``SiteCrawlRepository`` (``db.site_crawl``) on real PostgreSQL, no facade.

At least one test per public method. The concurrent-writer case (the write
lock) is covered in test_wz_storage.py.
"""

from __future__ import annotations

import pytest

pytest.importorskip("psycopg2")

from test.repo_helpers import query  # noqa: E402 - after the importorskip


@pytest.fixture()
def db(pg_core_db):
    """A plain Database with an empty crawl cache."""
    return pg_core_db


def _row(website: str, status: str = "ok", **extra) -> dict:
    return {"website": website, "final_url": f"{website}/", "compact_doc": "{}",
            "content_hash": "h1", "signal_score": 3, "fetch_method": "http",
            "status": status, **extra}


class TestUpsertAndGet:
    def test_insert_then_refresh(self, db) -> None:
        db.site_crawl.upsert_site_crawl(_row("https://a.example.de"))
        first = db.site_crawl.get_site_crawl("https://a.example.de")
        assert (first["status"], first["content_hash"], first["signal_score"]) == ("ok", "h1", 3)
        db.site_crawl.upsert_site_crawl(_row("https://a.example.de", status="dead",
                                             content_hash="h2"))
        second = db.site_crawl.get_site_crawl("https://a.example.de")
        assert (second["status"], second["content_hash"]) == ("dead", "h2")
        assert second["fetched_at"] >= first["fetched_at"]
        assert query(db, "SELECT COUNT(*) FROM site_crawl_cache") == [(1,)]

    def test_defaults_for_a_bare_row(self, db) -> None:
        db.site_crawl.upsert_site_crawl({"website": "https://b.example.de"})
        row = db.site_crawl.get_site_crawl("https://b.example.de")
        assert (row["status"], row["signal_score"], row["compact_doc"]) == ("empty", 0, "")

    def test_failed_write_rolls_back_and_raises(self, db) -> None:
        with pytest.raises(Exception):
            db.site_crawl.upsert_site_crawl({"website": None})
        db.site_crawl.upsert_site_crawl(_row("https://c.example.de"))  # connection usable
        assert db.site_crawl.get_site_crawl("https://c.example.de") is not None

    def test_unknown_site_is_none(self, db) -> None:
        assert db.site_crawl.get_site_crawl("https://fehlt.example.de") is None


class TestIterSiteCrawl:
    def test_streams_in_website_order_with_filters(self, db) -> None:
        for site, status in (("https://c.example.de", "ok"), ("https://a.example.de", "dead"),
                             ("https://b.example.de", "ok")):
            db.site_crawl.upsert_site_crawl(_row(site, status=status))
        assert [row["website"] for row in db.site_crawl.iter_site_crawl()] == [
            "https://a.example.de", "https://b.example.de", "https://c.example.de",
        ]
        assert [row["website"] for row in db.site_crawl.iter_site_crawl(
            limit=1, statuses=("ok",))] == ["https://b.example.de"]
        # The stream ended its transaction: the connection is not left idle in one.
        assert db.conn.info.transaction_status == 0


class TestBatchReads:
    def test_filter_uncrawled_keeps_order_and_drops_duplicates(self, db) -> None:
        db.site_crawl.upsert_site_crawl(_row("https://b.example.de", status="dead"))
        websites = ["https://c.example.de", "https://b.example.de", "",
                    "https://a.example.de", "https://c.example.de"]
        assert db.site_crawl.filter_uncrawled_websites(websites) == [
            "https://c.example.de", "https://a.example.de",
        ]

    def test_get_site_crawls_in_input_order(self, db) -> None:
        for site in ("https://a.example.de", "https://b.example.de"):
            db.site_crawl.upsert_site_crawl(_row(site))
        rows = db.site_crawl.get_site_crawls(
            ["https://b.example.de", "https://fehlt.example.de", "https://a.example.de"])
        assert [row["website"] for row in rows] == [
            "https://b.example.de", "https://a.example.de",
        ]
        assert rows[0]["compact_doc"] == "{}" and rows[0]["status"] == "ok"
