"""Tests for the WZ 2025 storage layer (PostgreSQL only).

Creates a throwaway database on the PostgreSQL test server (the
``pg_module_database`` fixture in conftest.py), resets its schema before every
test and drops it at the end.
Covers:

1. Schema: ``WzStore.WZ_DDL`` (what the export script writes) is the
   DDL of the Alembic baseline revision; ``wz_tables_exist`` notices a column
   an older table lacks. The revision's catch-up itself is covered in
   test_migrations.py.
2. Runs: the same config_key resumes the run, another key creates a new one.
3. Pointers: publish / unpublish / delete fall back correctly, a newer refusal
   wins, an error never becomes current, an older published run never takes
   a pointer from a newer one.
4. Website join: a company inserted after classification gets its codes.
5. Queue: content changes and the attempt limit; ``count_wz_scope`` agrees
   with ``get_wz_docs_to_classify``; a site whose newer content keeps failing
   stops after the limit and counts as failed, its old verdict intact.
6. An error never overwrites a coded verdict of the same run; retrieval
   entries of different embedding spaces or index files coexist.
7. Scopes: the whitelist, all three Verbände labels, the OSM contact rule.
8. ``upsert_site_crawl`` from several threads loses no rows.
9. ``iter_wz_assignments`` chunks and always ends its transaction.
10. A ``BaseException`` mid-write or mid-read rolls back; lock waits end in
    the retryable ``WZBusyError``; a stalled lock holder is cut off.

The schema and scope pins at the top run without a server; everything else
is skipped when PostgreSQL is unreachable.
"""
from __future__ import annotations

import json
import threading
import time

import pytest

pytest.importorskip("psycopg2")

import psycopg2  # noqa: E402
import psycopg2.errors  # noqa: E402
import psycopg2.extensions  # noqa: E402
import psycopg2.extras  # noqa: E402
from database.connection import Database  # noqa: E402
from database.wz import WzStore  # noqa: E402
from database.wz import scope as wz_scope  # noqa: E402
from test.revision_ddl import baseline_revision, create, revision_module  # noqa: E402 - after the importorskip above

RUN_FIELDS = {
    "classifier_version": "wz-1",
    "wz_version": "WZ 2025",
    "judge_model": "gemini-2.5-flash-lite",
    "top_k": 10,
    "prompt_sha256": "p" * 64,
    "embedding_space_key": "gemini-embedding-001/1536/DOC+QUERY",
    "index_sha256": "i" * 64,
}


# =========================================================================
# Pins that need no server
# =========================================================================

def test_wz_ddl_is_the_baseline_revision_ddl():
    revision = baseline_revision()
    assert WzStore(revision).WZ_DDL == WzStore.WZ_DDL
    assert (revision.WZ_ADDED_COLUMNS + revision_module("0002").WZ_ADDED_COLUMNS
            == WzStore._WZ_ADDED_COLUMNS)


def test_scope_whitelist_is_pinned():
    """A scope that silently changes measures a different set of companies."""
    assert wz_scope.VERBAENDE_SOURCES == (
        "verbaende.com", "verbaende Leads", "verbaende Partners",
    )
    assert dict(wz_scope.SCOPES) == {
        "eligible": (
            "(c.source IN ('verbaende.com', 'verbaende Leads', "
            "'verbaende Partners')"
            " OR (c.source LIKE 'osm%' AND c.ceo_name IS NOT NULL"
            " AND c.ceo_name <> '' AND lower(c.ceo_name) <> 'unavailable'))"
        ),
        "all_sites": (
            "((c.source IN ('verbaende.com', 'verbaende Leads', "
            "'verbaende Partners') AND COALESCE(c.junk_website, FALSE) = FALSE)"
            " OR (c.source LIKE 'osm%' AND COALESCE(c.junk_website, FALSE) = FALSE)"
            " OR (c.source = 'overture' AND COALESCE(c.junk_website, FALSE) = FALSE)"
            " OR ((c.source IS NULL OR NOT (c.source IN ('verbaende.com', "
            "'verbaende Leads', 'verbaende Partners') OR c.source LIKE 'osm%'"
            " OR c.source = 'overture'))"
            " AND COALESCE(c.junk_website, FALSE) = FALSE))"
        ),
    }
    assert [name for name, _ in wz_scope.scope_parts("eligible")] == [
        "verbaende", "osm_contact",
    ]
    assert [name for name, _ in wz_scope.scope_parts("all_sites")] == [
        "verbaende", "osm", "overture", "other",
    ]


def test_scope_whitelist_is_read_only_and_rejects_unknown_names():
    with pytest.raises(TypeError):
        wz_scope.SCOPES["all"] = "TRUE"  # type: ignore[index]
    for name in ("all", "", None, "eligible OR TRUE", ["eligible"]):
        with pytest.raises(ValueError):
            wz_scope.scope_sql(name)


# =========================================================================
# Server fixtures
# =========================================================================

@pytest.fixture(scope="module")
def wz_database(pg_module_database):
    """This module's own throwaway database, dropped however the module ends."""
    return pg_module_database()


@pytest.fixture()
def db(wz_database):
    """A connected manager on a freshly reset schema."""
    manager = Database(dict(wz_database))
    assert manager.connect(quiet=True)
    try:
        cur = manager.conn.cursor()
        cur.execute("DROP SCHEMA public CASCADE")
        cur.execute("CREATE SCHEMA public")
        cur.execute(
            """
            CREATE TABLE companies (
                id           SERIAL PRIMARY KEY,
                name         TEXT,
                website      TEXT,
                source       TEXT,
                ceo_name     TEXT,
                junk_website BOOLEAN DEFAULT FALSE,
                email        TEXT,
                -- What the AI Enricher filter reads (WZSelection).
                plz          TEXT,
                country      TEXT,
                industry     TEXT
            )
            """
        )
        manager.conn.commit()
        cur.close()
        create(manager.conn, "SITE_CRAWL_DDL", "WZ_DDL", "WZ_KEY_FP_DDL")
        yield manager
    finally:
        manager.disconnect()


@pytest.fixture()
def wz(db):
    """The WZ store on the test's connection."""
    return WzStore(db)


# =========================================================================
# Helpers
# =========================================================================

def _run(db, key: str = "cfg-a", published: bool = False, **overrides) -> int:
    run_id, _ = WzStore(db).get_or_create_wz_run(key, {**RUN_FIELDS, **overrides})
    if published:
        WzStore(db).set_wz_run_published(run_id, True)
    return run_id


def _company(db, website, source="osm", ceo_name="Max Muster") -> int:
    cur = db.conn.cursor()
    cur.execute(
        "INSERT INTO companies (name, website, source, ceo_name) "
        "VALUES (%s, %s, %s, %s) RETURNING id",
        (f"Firma {website}", website, source, ceo_name),
    )
    company_id = cur.fetchone()[0]
    db.conn.commit()
    cur.close()
    return company_id


def _crawl(db, website, content_hash="h1", status="ok") -> None:
    db.site_crawl.upsert_site_crawl({
        "website": website, "content_hash": content_hash, "status": status,
        "compact_doc": json.dumps({"website": website}), "signal_score": 120,
    })


def _coded(website, *codes, content_hash="h1") -> dict:
    return {
        "website": website, "content_hash": content_hash, "outcome": "coded",
        "language": "de", "score_margin": 0.05, "evidence": "Wir beraten",
        "reasoning": "Beratung", "prompt_tokens": 900, "output_tokens": 60,
        "codes": [
            {"code": code, "confidence": 0.8, "self_confidence": "hoch",
             "retriever_rank": rank}
            for rank, code in enumerate(codes or ("70.20.0",), start=1)
        ],
    }


def _refused(website, content_hash="h1") -> dict:
    return {"website": website, "content_hash": content_hash,
            "outcome": "refused", "reasoning": "KEINER"}


def _error(website, content_hash="h1") -> dict:
    return {"website": website, "content_hash": content_hash,
            "outcome": "error", "error": "DeadlineExceeded"}


def _rows(db, sql: str, params: tuple = ()) -> list[tuple]:
    cur = db.conn.cursor()
    cur.execute(sql, params)
    rows = cur.fetchall()
    cur.close()
    db.conn.rollback()
    return rows


def _current(db) -> dict[str, int]:
    return dict(_rows(db, "SELECT website, run_id FROM wz_site_current"))


def _result(db, website, run_id) -> dict:
    cur = db.conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    cur.execute(
        "SELECT * FROM wz_site_results WHERE website = %s AND run_id = %s",
        (website, run_id),
    )
    row = cur.fetchone()
    cur.close()
    db.conn.rollback()
    return dict(row) if row else {}


# =========================================================================
# 1. Schema
# =========================================================================

class TestSchema:
    def test_an_older_table_lacks_an_added_column_until_migrated(self, db, wz):
        """A database whose wz_batch_jobs predates estimated_tokens gets it."""
        run = _run(db)
        wz.create_wz_batch_job(run, "old-job", [], worst_case_usd=1.0)
        cur = db.conn.cursor()
        cur.execute("ALTER TABLE wz_batch_jobs DROP COLUMN estimated_tokens")
        db.conn.commit()
        cur.close()
        assert wz.wz_tables_exist()
        assert not wz.wz_tables_exist(with_added_columns=True)
        assert wz.get_wz_batch_jobs()[0]["estimated_tokens"] is None
        create(db.conn, "WZ_ADDED_COLUMN_DDL")  # what the baseline revision runs
        assert wz.wz_tables_exist(with_added_columns=True)
        assert wz.get_wz_batch_jobs()[0]["estimated_tokens"] is None
        wz.create_wz_batch_job(run, "new-job", [], estimated_tokens=1234)
        assert wz.get_wz_batch_jobs()[1]["estimated_tokens"] == 1234

# =========================================================================
# 2. Runs
# =========================================================================

class TestRuns:
    def test_same_config_key_resumes_the_run(self, db, wz):
        run_id, created = wz.get_or_create_wz_run("cfg-a", dict(RUN_FIELDS))
        assert created
        wz.finish_wz_run(run_id, "quota_exhausted")
        again, created = wz.get_or_create_wz_run("cfg-a", dict(RUN_FIELDS))
        assert (again, created) == (run_id, False)
        run = wz.list_wz_runs()[0]
        assert run["status"] == "running" and run["finished_at"] is None

    def test_another_config_key_creates_a_new_run(self, db, wz):
        first = _run(db, "cfg-a")
        second = _run(db, "cfg-b", judge_model="gemini-2.5-flash", thinking_budget=512)
        assert second != first
        assert [r["id"] for r in wz.list_wz_runs()] == [second, first]

    def test_a_key_reused_with_other_settings_is_refused(self, db):
        _run(db, "cfg-a", temperature=0.1)
        assert _run(db, "cfg-a", temperature=0.1)  # REAL round trip still matches
        with pytest.raises(ValueError, match="judge_model"):
            _run(db, "cfg-a", temperature=0.1, judge_model="other")

    def test_fields_are_validated(self, db, wz):
        with pytest.raises(ValueError, match="missing"):
            wz.get_or_create_wz_run("k", {**RUN_FIELDS, "top_k": None})
        with pytest.raises(ValueError, match="unknown"):
            wz.get_or_create_wz_run("k", {**RUN_FIELDS, "judge": "x"})
        with pytest.raises(ValueError):
            wz.get_or_create_wz_run("", dict(RUN_FIELDS))

    def test_usage_accumulates_and_finish_records_the_end(self, db, wz):
        run = _run(db)
        wz.add_wz_run_usage(run, {"sites_coded": 3, "prompt_tokens": 1000,
                                  "cost_usd": 0.00123})
        wz.add_wz_run_usage(run, {"sites_coded": 2, "cost_usd": 0.0001})
        wz.finish_wz_run(run, "completed")
        row = wz.list_wz_runs()[0]
        assert (row["sites_coded"], row["prompt_tokens"]) == (5, 1000)
        assert row["cost_usd"] == pytest.approx(0.00133)
        assert row["status"] == "completed" and row["finished_at"] is not None
        with pytest.raises(ValueError):
            wz.add_wz_run_usage(run, {"tokens": 1})
        with pytest.raises(ValueError):
            wz.finish_wz_run(run, "running")
        with pytest.raises(ValueError):
            wz.finish_wz_run(run + 99, "completed")

    def test_measured_cost_needs_enough_sites(self, db, wz):
        run = _run(db)
        wz.add_wz_run_usage(run, {"sites_coded": 150, "sites_refused": 10,
                                  "cost_usd": 0.08})
        assert wz.get_wz_measured_cost(RUN_FIELDS["judge_model"]) is None
        wz.add_wz_run_usage(run, {"sites_coded": 40, "cost_usd": 0.02})
        assert wz.get_wz_measured_cost(RUN_FIELDS["judge_model"]) == pytest.approx(
            0.10 / 200
        )
        assert wz.get_wz_measured_cost("another-model", min_sites=1) is None


# =========================================================================
# 3. Pointers
# =========================================================================

class TestPointers:
    def test_an_unpublished_run_never_becomes_current(self, db, wz):
        run = _run(db)
        wz.store_wz_results(run, [_coded("a.de")])
        assert _current(db) == {}

    def test_publish_unpublish_and_delete_fall_back(self, db, wz):
        old = _run(db, "cfg-old", published=True)
        new = _run(db, "cfg-new")
        wz.store_wz_results(old, [_coded("a.de", "70.20.0"), _coded("b.de", "43.21.0")])
        wz.store_wz_results(new, [_coded("a.de", "62.01.0")])
        assert _current(db) == {"a.de": old, "b.de": old}

        assert wz.set_wz_run_published(new, True) == 1
        assert _current(db) == {"a.de": new, "b.de": old}
        assert wz.get_wz_codes_for_website("a.de")[0]["code"] == "62.01.0"

        assert wz.set_wz_run_published(new, False) == 1
        assert _current(db) == {"a.de": old, "b.de": old}

        wz.set_wz_run_published(new, True)
        assert wz.delete_wz_run(new) == 1
        assert _current(db) == {"a.de": old, "b.de": old}
        assert wz.delete_wz_run(old) == 2
        assert _current(db) == {}
        assert _rows(db, "SELECT count(*) FROM wz_site_codes") == [(0,)]
        assert wz.delete_wz_run(old) == 0
        with pytest.raises(ValueError):
            wz.set_wz_run_published(old, True)

    def test_a_newer_refusal_wins_over_an_older_code(self, db, wz):
        old = _run(db, "cfg-old", published=True)
        new = _run(db, "cfg-new", published=True)
        company = _company(db, "a.de")
        wz.store_wz_results(old, [_coded("a.de")])
        wz.store_wz_results(new, [_refused("a.de")])
        assert _current(db) == {"a.de": new}
        assert wz.get_wz_codes_for_website("a.de") == []
        assert wz.get_wz_codes_for_companies([company]) == {company: []}

    def test_an_error_never_becomes_current(self, db, wz):
        old = _run(db, "cfg-old", published=True)
        new = _run(db, "cfg-new", published=True)
        wz.store_wz_results(old, [_coded("a.de")])
        wz.store_wz_results(new, [_error("a.de")])
        assert _current(db) == {"a.de": old}
        wz.set_wz_run_published(old, False)
        assert _current(db) == {}

    def test_an_older_published_run_does_not_take_the_pointer(self, db, wz):
        old = _run(db, "cfg-old", published=True)
        new = _run(db, "cfg-new", published=True)
        wz.store_wz_results(new, [_coded("a.de", "62.01.0")])
        wz.store_wz_results(old, [_coded("a.de", "70.20.0")])
        assert _current(db) == {"a.de": new}

    def test_recompute_repairs_pointers(self, db, wz):
        run = _run(db, published=True)
        wz.store_wz_results(run, [_coded("a.de"), _coded("b.de")])
        cur = db.conn.cursor()
        cur.execute("DELETE FROM wz_site_current")
        db.conn.commit()
        cur.close()
        assert wz.recompute_wz_current(["b.de", "b.de", ""]) == 1
        assert _current(db) == {"b.de": run}
        assert wz.recompute_wz_current() == 1
        assert wz.recompute_wz_current() == 0
        assert _current(db) == {"a.de": run, "b.de": run}

    def test_pointer_writes_serialise_on_one_lock(self, db, wz, wz_database):
        """Store, unpublish, recompute and delete all wait for each other.

        Another PC holds the advisory lock here. Each write must wait for it
        instead of moving pointers from a snapshot that misses the other
        side's work, and give up after WZ_LOCK_TIMEOUT with the retryable
        WZBusyError rather than wait for as long as the holder lives.
        """
        run = _run(db, published=True)
        wz.WZ_LOCK_TIMEOUT = "200ms"
        holder = psycopg2.connect(**wz_database)
        try:
            holder.cursor().execute(
                "SELECT pg_advisory_xact_lock(%s)",
                (WzStore._WZ_POINTER_LOCK,),
            )
            writes = (
                lambda: wz.store_wz_results(run, [_coded("a.de")]),
                lambda: wz.set_wz_run_published(run, False),
                lambda: wz.recompute_wz_current(),
                lambda: wz.delete_wz_run(run),
            )
            for write in writes:
                started = time.monotonic()
                with pytest.raises(WzStore.WZBusyError) as raised:
                    write()
                assert time.monotonic() - started < 5
                assert isinstance(raised.value.__cause__,
                                  psycopg2.errors.LockNotAvailable)
                idle = psycopg2.extensions.TRANSACTION_STATUS_IDLE
                assert db.conn.get_transaction_status() == idle
            holder.rollback()  # the other side commits: the lock is free
            assert wz.store_wz_results(run, [_coded("a.de")]) == 1
        finally:
            holder.close()

    def test_a_stalled_lock_holder_is_cut_off_by_the_server(self, db, wz, wz_database):
        """A PC that stalls mid-transaction loses its session, and its lock.

        Without WZ_IDLE_TIMEOUT the server keeps such a session, and the
        pointer lock with it, until TCP keepalive gives up on the client.
        """
        run = _run(db, published=True)
        stalled = Database(dict(wz_database))
        assert stalled.connect(quiet=True)
        stalled_wz = WzStore(stalled)
        stalled_wz.WZ_IDLE_TIMEOUT = "1s"
        try:
            with pytest.raises(psycopg2.Error):
                with stalled_wz._wz_transaction(pointer_lock=True) as cursor:
                    time.sleep(2.5)  # asleep while holding the pointer lock
                    cursor.execute("SELECT 1")
            assert stalled.conn.closed  # the server ended the session
        finally:
            stalled.disconnect()
        wz.WZ_LOCK_TIMEOUT = "2s"
        assert wz.store_wz_results(run, [_coded("a.de")]) == 1

    def test_list_counts_current_sites(self, db, wz):
        run = _run(db, published=True)
        wz.store_wz_results(run, [_coded("a.de"), _refused("b.de"), _error("c.de")])
        assert wz.list_wz_runs()[0]["current_sites"] == 2

    def test_compare_pairs_primaries_on_the_same_document(self, db, wz):
        a = _run(db, "cfg-a")
        b = _run(db, "cfg-b")
        wz.store_wz_results(a, [_coded("a.de", "70.20.0"), _coded("b.de", "43.21.0"),
                                _coded("c.de", content_hash="old"), _error("d.de")])
        wz.store_wz_results(b, [_coded("a.de", "70.20.0"), _refused("b.de"),
                                _coded("c.de", content_hash="new"), _coded("d.de")])
        assert wz.compare_wz_runs(a, b) == [
            ("a.de", "70.20.0", "70.20.0"),
            ("b.de", "43.21.0", ""),
        ]


# =========================================================================
# 4. Companies resolve through the website at read time
# =========================================================================

class TestWebsiteJoin:
    def test_a_company_inserted_after_classification_gets_the_codes(self, db, wz):
        run = _run(db, published=True)
        first = _company(db, "a.de")
        wz.store_wz_results(run, [_coded("a.de", "70.20.0", "62.01.0")])
        later = _company(db, "a.de", source="verbaende Leads")
        other = _company(db, "unclassified.de")

        codes = wz.get_wz_codes_for_companies([first, later, other])
        assert set(codes) == {first, later}
        assert [c["code"] for c in codes[later]] == ["70.20.0", "62.01.0"]
        assert codes[later][0]["rank"] == 1 and codes[later][0]["run_id"] == run

        assignments = sorted(
            (row for chunk in wz.iter_wz_assignments() for row in chunk),
            key=lambda row: row[0],
        )
        assert assignments == [(first, "70.20.0", "62.01.0", None, None),
                               (later, "70.20.0", "62.01.0", None, None)]


class TestCodeStore:
    """``load_wz_code_store`` and ``get_wz_fingerprint`` (the WZ tab's data)."""

    @staticmethod
    def _add_watermark_sources(db) -> None:
        cur = db.conn.cursor()
        cur.execute("ALTER TABLE companies ADD COLUMN updated_at "
                    "TIMESTAMPTZ NOT NULL DEFAULT NOW()")
        cur.execute("CREATE TABLE contact_forms (company_id INT, status TEXT, "
                    "updated_at TIMESTAMPTZ)")
        db.conn.commit()
        cur.close()

    def test_a_load_asked_to_stop_ends_after_the_chunk_and_rolls_back(self, db, wz):
        from database.wz.code_store import WZLoadCancelled

        run = _run(db, published=True)
        for site in ("a.de", "b.de", "c.de"):
            _company(db, site)
        wz.store_wz_results(run, [_coded("a.de"), _coded("b.de"), _coded("c.de")])
        polls = []
        with pytest.raises(WZLoadCancelled):
            wz.load_wz_code_store(chunk_size=1, should_stop=lambda: polls.append(1) or True)
        assert polls == [1]  # stopped after the first chunk
        assert wz.load_wz_code_store().n == 3  # the connection is usable again

    def test_load_carries_codes_refusals_junk_and_later_companies(self, db, wz):
        from database.wz.code_store import NO_CODE, WZNodeIndex

        index = WZNodeIndex.default()
        run = _run(db, published=True)
        first = _company(db, "a.de")
        junk = _company(db, "j.de")
        refused = _company(db, "r.de")
        _company(db, "unclassified.de")
        wz.store_wz_results(run, [
            _coded("a.de", "70.20.0", "62.10.1", "70.10.1", "62.90.0"),
            _coded("j.de"), _refused("r.de"),
        ])
        later = _company(db, "a.de")
        cur = db.conn.cursor()
        cur.execute("UPDATE companies SET junk_website = TRUE WHERE id = %s", (junk,))
        db.conn.commit()
        cur.close()

        store = wz.load_wz_code_store()
        assert store.ids.tolist() == sorted([first, junk, refused, later])
        row = {cid: i for i, cid in enumerate(store.ids.tolist())}
        assert [index.codes[c] for c in store.codes[row[later]]] == [
            "70.20.0", "62.10.1", "70.10.1", "62.90.0"]
        assert store.codes[row[refused]].tolist() == [NO_CODE] * 4
        assert store.junk[row[junk]] and not store.junk[row[first]]
        assert store.site_h[row[first]] == store.site_h[row[later]]
        assert _rows_in_transaction(db) == 0

    def test_fingerprint_needs_the_watermark(self, db, wz):
        assert wz.get_wz_fingerprint() is None  # no companies.updated_at here

    def test_fingerprint_follows_store_publish_unpublish_and_delete(self, db, wz):
        self._add_watermark_sources(db)
        run = _run(db)
        _company(db, "a.de")
        seen = [wz.get_wz_fingerprint()]
        assert seen[0] is not None and wz.get_wz_fingerprint() == seen[0]

        wz.set_wz_run_published(run, True)
        seen.append(wz.get_wz_fingerprint())
        wz.store_wz_results(run, [_coded("a.de")])
        seen.append(wz.get_wz_fingerprint())
        wz.set_wz_run_published(run, False)
        seen.append(wz.get_wz_fingerprint())
        wz.delete_wz_run(run)
        seen.append(wz.get_wz_fingerprint())
        assert len(set(seen)) == len(seen)
        assert wz.get_wz_fingerprint() == seen[-1]


# =========================================================================
# 5. Queue
# =========================================================================

class TestQueue:
    def test_content_change_requeues_and_status_must_be_ok(self, db, wz):
        run = _run(db)
        _crawl(db, "a.de", "h1")
        _crawl(db, "dead.de", "", status="dead")
        sites = ["a.de", "dead.de", "never-crawled.de"]
        docs = wz.get_wz_docs_to_classify(sites, run)
        assert [(d["website"], d["previous_outcome"], d["attempts"]) for d in docs] == [
            ("a.de", None, 0)
        ]
        assert json.loads(docs[0]["compact_doc"]) == {"website": "a.de"}

        wz.store_wz_results(run, [_coded("a.de", content_hash="h1")])
        assert wz.get_wz_docs_to_classify(sites, run) == []

        _crawl(db, "a.de", "h2")  # the site changed
        docs = wz.get_wz_docs_to_classify(sites, run)
        assert [(d["website"], d["content_hash"], d["previous_outcome"])
                for d in docs] == [("a.de", "h2", "coded")]
        other_run = _run(db, "cfg-b")
        assert wz.get_wz_docs_to_classify(sites, other_run)[0]["website"] == "a.de"

    def test_errors_retry_until_max_attempts_per_document(self, db, wz):
        run = _run(db)
        _crawl(db, "a.de", "h1")
        for attempt in (1, 2, 3):
            queue = wz.get_wz_docs_to_classify(["a.de"], run)
            assert [doc["website"] for doc in queue] == ["a.de"]
            wz.store_wz_results(run, [_error("a.de", "h1")])
            assert _result(db, "a.de", run)["attempts"] == attempt
        assert wz.get_wz_docs_to_classify(["a.de"], run) == []
        assert wz.get_wz_docs_to_classify(["a.de"], run, max_attempts=4) != []

        _crawl(db, "a.de", "h2")  # a new document gets fresh attempts
        assert len(wz.get_wz_docs_to_classify(["a.de"], run)) == 1
        wz.store_wz_results(run, [_error("a.de", "h2")])
        assert _result(db, "a.de", run)["attempts"] == 1

    def test_count_scope_agrees_with_the_queue(self, db, wz):
        run = _run(db, published=True)
        for site in ("a.de", "b.de", "c.de", "d.de", "e.de", "f.de"):
            _company(db, site)
        _company(db, "a.de", source="verbaende Partners")  # two companies, one site
        _company(db, "", source="osm")  # no website: not counted
        _crawl(db, "a.de")
        _crawl(db, "b.de")
        _crawl(db, "c.de")
        _crawl(db, "d.de")
        _crawl(db, "e.de", status="junk")
        wz.store_wz_results(run, [_coded("a.de"), _refused("b.de")])
        for _ in range(3):
            wz.store_wz_results(run, [_error("c.de")])

        counts = wz.count_wz_scope("eligible", run)
        websites = wz.get_wz_scope_websites("eligible")
        queue = wz.get_wz_docs_to_classify(websites, run)
        assert counts["to_classify"] == len(queue) == 1  # d.de
        assert wz.get_wz_queue_websites(websites, run) == ["d.de"]
        assert counts == {
            "websites": 6, "companies": 7, "crawled": 5, "crawled_ok": 4,
            "uncrawled": 1, "published": 2, "classified": 2, "failed": 1,
            "to_classify": 1, "verbaende_websites": 1, "verbaende_companies": 1,
            "osm_contact_websites": 6, "osm_contact_companies": 6,
        }
        assert counts["crawled_ok"] == (counts["classified"] + counts["failed"]
                                        + counts["to_classify"])
        without_run = wz.count_wz_scope("eligible")
        assert (without_run["classified"], without_run["failed"],
                without_run["to_classify"]) == (2, 0, 2)  # c.de and d.de

    def test_all_sites_splits_by_source_and_skips_junk(self, db, wz):
        _company(db, "v.de", source="verbaende Leads", ceo_name="")
        _company(db, "o.de", source="osm_medical", ceo_name="")
        _company(db, "ov.de", source="overture", ceo_name="")
        _company(db, "x.de", source=None, ceo_name="")
        _company(db, "k.de", source="kmu-berater", ceo_name="")
        _company(db, "", source="overture")  # no website: not counted
        junk = _company(db, "junk.de", source="overture")
        shared_junk = _company(db, "o.de", source="overture")
        cur = db.conn.cursor()
        cur.execute("UPDATE companies SET junk_website = TRUE WHERE id IN (%s, %s)",
                    (junk, shared_junk))
        db.conn.commit()
        cur.close()

        assert wz.get_wz_scope_websites("all_sites") == [
            "k.de", "o.de", "ov.de", "v.de", "x.de"]  # o.de via its OSM row
        assert wz.get_wz_scope_website_parts("all_sites") == {
            "v.de": ("verbaende",), "o.de": ("osm",), "ov.de": ("overture",),
            "x.de": ("other",), "k.de": ("other",)}
        counts = wz.count_wz_scope("all_sites")
        assert (counts["websites"], counts["overture_websites"],
                counts["other_websites"]) == (5, 1, 2)

    def test_filter_uncrawled_keeps_order(self, db):
        _crawl(db, "b.de")
        _crawl(db, "dead.de", status="dead")
        assert db.site_crawl.filter_uncrawled_websites(
            ["c.de", "b.de", "a.de", "c.de", "dead.de", ""]
        ) == ["c.de", "a.de"]


class TestPendingTries:
    """A site whose newer content keeps failing must stop being queued.

    The verdict on the old content stays in place (with its codes and the
    pointer); the failed tries on the new content are counted next to it.
    Before, each such error was dropped, the site was queued forever and
    WZ_MAX_ATTEMPTS never applied.
    """

    @staticmethod
    def _progress(db, run) -> tuple[int, int, int]:
        counts = WzStore(db).count_wz_scope("eligible", run)
        return counts["classified"], counts["failed"], counts["to_classify"]

    def test_a_changed_site_that_keeps_failing_stops_and_counts_as_failed(self, db, wz):
        run = _run(db, published=True)
        _company(db, "a.de")
        _crawl(db, "a.de", "h1")
        wz.store_wz_results(run, [_coded("a.de", "70.20.0", content_hash="h1")])
        _crawl(db, "a.de", "h2")  # the site changed

        for spent in (0, 1, 2):
            queue = wz.get_wz_docs_to_classify(["a.de"], run)
            assert [(d["website"], d["attempts"]) for d in queue] == [("a.de", spent)]
            assert wz.store_wz_results(run, [_error("a.de", "h2")]) == 1
        assert wz.get_wz_docs_to_classify(["a.de"], run) == []
        assert self._progress(db, run) == (0, 1, 0)

        row = _result(db, "a.de", run)
        assert (row["outcome"], row["content_hash"], row["attempts"]) == (
            "coded", "h1", 1
        )
        assert (row["pending_hash"], row["pending_attempts"],
                row["pending_error"]) == ("h2", 3, "DeadlineExceeded")
        assert [c["code"] for c in wz.get_wz_codes_for_website("a.de")] == [
            "70.20.0"
        ]
        assert _current(db) == {"a.de": run}

        # A verdict on the new content replaces the old one and clears it all.
        assert wz.store_wz_results(run, [_coded("a.de", "43.21.0",
                                                content_hash="h2")]) == 1
        row = _result(db, "a.de", run)
        assert (row["content_hash"], row["pending_hash"],
                row["pending_attempts"], row["pending_error"]) == ("h2", None, 0, None)
        assert self._progress(db, run) == (1, 0, 0)

    def test_a_refused_site_whose_new_content_fails_keeps_its_refusal(self, db, wz):
        run = _run(db, published=True)
        _company(db, "a.de")
        _crawl(db, "a.de", "h1")
        wz.store_wz_results(run, [_refused("a.de", "h1")])
        _crawl(db, "a.de", "h2")
        assert wz.store_wz_results(run, [_error("a.de", "h2")]) == 1

        row = _result(db, "a.de", run)
        assert (row["outcome"], row["content_hash"]) == ("refused", "h1")
        assert (row["pending_hash"], row["pending_attempts"]) == ("h2", 1)
        assert _current(db) == {"a.de": run}
        queue = wz.get_wz_docs_to_classify(["a.de"], run)
        assert [d["attempts"] for d in queue] == [1]  # one of three tries used
        assert self._progress(db, run) == (0, 0, 1)

        for _ in range(2):
            wz.store_wz_results(run, [_error("a.de", "h2")])
        assert wz.get_wz_docs_to_classify(["a.de"], run) == []
        assert self._progress(db, run) == (0, 1, 0)
        assert _result(db, "a.de", run)["outcome"] == "refused"

    def test_pending_tries_restart_when_the_content_changes_again(self, db, wz):
        run = _run(db)
        _crawl(db, "a.de", "h1")
        wz.store_wz_results(run, [_coded("a.de", content_hash="h1")])
        _crawl(db, "a.de", "h2")
        for _ in range(3):
            wz.store_wz_results(run, [_error("a.de", "h2")])
        assert wz.get_wz_docs_to_classify(["a.de"], run) == []

        _crawl(db, "a.de", "h3")
        assert [d["attempts"] for d in wz.get_wz_docs_to_classify(["a.de"], run)] == [
            0
        ]
        wz.store_wz_results(run, [_error("a.de", "h3")])
        row = _result(db, "a.de", run)
        assert (row["pending_hash"], row["pending_attempts"]) == ("h3", 1)
        assert wz.get_wz_docs_to_classify(["a.de"], run, max_attempts=1) == []


# =========================================================================
# 6. Writes
# =========================================================================

class TestWrites:
    def test_an_error_never_overwrites_a_coded_verdict(self, db, wz):
        run = _run(db, published=True)
        wz.store_wz_results(run, [_coded("a.de", "70.20.0", "62.01.0")])
        assert wz.store_wz_results(run, [_error("a.de")]) == 0
        row = _result(db, "a.de", run)
        assert (row["outcome"], row["error"], row["attempts"]) == ("coded", None, 1)
        # Same document as the verdict: not even a pending try is recorded.
        assert (row["pending_hash"], row["pending_attempts"]) == (None, 0)
        assert [c["code"] for c in wz.get_wz_codes_for_website("a.de")] == [
            "70.20.0", "62.01.0"
        ]
        assert _current(db) == {"a.de": run}

    def test_a_new_verdict_replaces_the_codes(self, db, wz):
        run = _run(db, published=True)
        wz.store_wz_results(run, [_coded("a.de", "70.20.0", "62.01.0")])
        wz.store_wz_results(run, [_coded("a.de", "43.21.0", content_hash="h2")])
        assert [c["code"] for c in wz.get_wz_codes_for_website("a.de")] == ["43.21.0"]
        wz.store_wz_results(run, [_refused("a.de", content_hash="h3")])
        assert _rows(db, "SELECT count(*) FROM wz_site_codes") == [(0,)]
        assert _current(db) == {"a.de": run}

    def test_a_batch_larger_than_one_page_is_stored_whole(self, db, wz):
        """execute_values sends 100 rows per statement; all pages count."""
        run = _run(db, published=True)
        batch = [_coded(f"s{i}.de", content_hash=f"h{i}") for i in range(250)]
        assert wz.store_wz_results(run, batch) == 250
        assert _rows(db, "SELECT count(*) FROM wz_site_codes WHERE run_id = %s",
                     (run,)) == [(250,)]
        assert len(_current(db)) == 250

    def test_malformed_batches_write_nothing(self, db, wz):
        run = _run(db)
        bad_batches = [
            [_coded("a.de"), _coded("a.de")],
            [_coded("a.de", "1", "2", "3", "4", "5")],
            [_coded("a.de", "70.20.0", "70.20.0")],
            [{**_refused("a.de"), "codes": [{"code": "70.20.0"}]}],
            [{**_coded("a.de"), "outcome": "maybe"}],
            [{**_coded("a.de"), "colour": "blue"}],
            [{**_coded("a.de"), "content_hash": None}],
        ]
        for batch in bad_batches:
            with pytest.raises(ValueError):
                wz.store_wz_results(run, batch)
        assert _rows(db, "SELECT count(*) FROM wz_site_results") == [(0,)]
        with pytest.raises(ValueError):
            wz.store_wz_results(run + 99, [_coded("a.de")])
        assert wz.store_wz_results(run, []) == 0

    def test_reusable_results_stay_inside_the_run(self, db, wz):
        run = _run(db, published=True)
        other = _run(db, "cfg-b")
        wz.store_wz_results(run, [
            _coded("a.de", "70.20.0", "62.01.0", content_hash="H"),
            _error("e.de", content_hash="E"),
        ])
        reusable = wz.get_wz_reusable_results(run, ["H", "E", "missing"])
        assert set(reusable) == {"H"}
        assert wz.get_wz_reusable_results(other, ["H"]) == {}

        copy = {**reusable["H"], "website": "b.de"}
        assert wz.store_wz_results(run, [copy]) == 1
        assert [c["code"] for c in wz.get_wz_codes_for_website("b.de")] == [
            "70.20.0", "62.01.0"
        ]
        assert _result(db, "b.de", run)["prompt_tokens"] == 0

    def test_retrieval_cache_follows_document_space_and_index(self, db, wz):
        _crawl(db, "a.de", "h1")
        _crawl(db, "b.de", "h1")
        candidates = [("70.20.0", 0.71), ("62.01.0", 0.65)]
        wz.store_wz_retrieval([
            {"website": "a.de", "content_hash": "h1", "embedding_space_key": "S",
             "index_sha256": "I", "candidates": candidates},
            {"website": "b.de", "content_hash": "stale", "embedding_space_key": "S",
             "index_sha256": "I", "candidates": candidates},
        ])
        assert wz.get_wz_retrieval(["a.de", "b.de"], "S", "I") == {
            "a.de": [("70.20.0", pytest.approx(0.71)), ("62.01.0", pytest.approx(0.65))]
        }
        assert wz.get_wz_retrieval(["a.de"], "other-space", "I") == {}
        assert wz.get_wz_retrieval(["a.de"], "S", "other-index") == {}

        _crawl(db, "a.de", "h2")  # the document changed: the entry is stale
        assert wz.get_wz_retrieval(["a.de"], "S", "I") == {}
        wz.store_wz_retrieval([{"website": "a.de", "content_hash": "h2",
                                "embedding_space_key": "S", "index_sha256": "I",
                                "candidates": candidates[:1]}])
        assert wz.get_wz_retrieval(["a.de"], "S", "I") == {
            "a.de": [("70.20.0", pytest.approx(0.71))]
        }
        with pytest.raises(ValueError):
            wz.store_wz_retrieval([{"website": "c.de", "candidates": candidates}])

    def test_retrieval_entries_of_two_spaces_or_indexes_coexist(self, db, wz):
        """Runs in another space or on another index build evict nothing."""
        _crawl(db, "a.de", "h1")

        def entry(space, index, code, score):
            return {"website": "a.de", "content_hash": "h1",
                    "embedding_space_key": space, "index_sha256": index,
                    "candidates": [(code, score)]}

        wz.store_wz_retrieval([entry("S1", "I1", "70.20.0", 0.7),
                               entry("S2", "I1", "62.01.0", 0.6)])
        wz.store_wz_retrieval([entry("S1", "I2", "43.21.0", 0.5)])
        expected = {("S1", "I1"): "70.20.0", ("S2", "I1"): "62.01.0",
                    ("S1", "I2"): "43.21.0"}
        for (space, index), code in expected.items():
            assert [c for c, _ in
                    wz.get_wz_retrieval(["a.de"], space, index)["a.de"]] == [code]
        assert _rows(db, "SELECT count(*) FROM wz_retrieval_cache") == [(3,)]
        with pytest.raises(ValueError, match="twice"):
            wz.store_wz_retrieval([entry("S1", "I1", "70.20.0", 0.7),
                                   entry("S1", "I1", "62.01.0", 0.6)])


# =========================================================================
# 7. Scopes
# =========================================================================

class TestScopes:
    def test_unknown_scope_raises(self, db, wz):
        for name in ("all", "eligible; DROP TABLE companies", ""):
            with pytest.raises(ValueError):
                wz.get_wz_scope_websites(name)
            with pytest.raises(ValueError):
                wz.count_wz_scope(name)

    def test_eligible_takes_every_verbaende_label_and_osm_with_contact(self, db, wz):
        included = {
            "verbaende-com.de": ("verbaende.com", None),
            "verbaende-leads.de": ("verbaende Leads", ""),
            "verbaende-partners.de": ("verbaende Partners", "unavailable"),
            "osm-contact.de": ("osm", "Erika Muster"),
            "osm-medical.de": ("osm_medical", "Dr. Hans Arzt"),
        }
        excluded = {
            "osm-empty.de": ("osm", ""),
            "osm-null.de": ("osm", None),
            "osm-unavailable.de": ("osm", "Unavailable"),
            "upper-osm.de": ("OSM", "Max Muster"),
            "manual.de": ("manual", "Max Muster"),
            "verbaende-typo.de": ("verbaende", "Max Muster"),
        }
        for website, (source, ceo) in {**included, **excluded}.items():
            _company(db, website, source=source, ceo_name=ceo)
        _company(db, None, source="verbaende Leads")

        websites = wz.get_wz_scope_websites("eligible")
        # Sorted by the database collation, which need not match Python's.
        assert len(websites) == len(set(websites))
        assert set(websites) == set(included)
        counts = wz.count_wz_scope("eligible")
        for unit in ("websites", "companies"):
            assert counts[f"verbaende_{unit}"] == 3
            assert counts[f"osm_contact_{unit}"] == 2
            assert counts[unit] == 5


# =========================================================================
# 8. Concurrency
# =========================================================================

class _SlowCommit(psycopg2.extensions.connection):
    """A connection that pauses before COMMIT.

    The race below is real but its window is microseconds wide: the thread
    that just ran its INSERT usually re-takes the connection before a waiting
    thread is scheduled. The pause holds the window open so the test fails
    reliably without the write lock (80 to 100 of 256 rows lost when
    measured) and passes with it, because the pause then happens under the
    lock.
    """

    def commit(self) -> None:
        time.sleep(0.002)
        super().commit()


def test_concurrent_upsert_site_crawl_loses_no_rows(db, wz_database):
    """Threads sharing one manager: a failing write must only lose itself.

    Without the write lock, one thread's failed statement (here an integer
    overflow) and its rollback land in another thread's open transaction on
    the shared connection: that thread's row is silently not committed, or
    its statement fails with "current transaction is aborted".
    """
    shared = Database({**wz_database, "connection_factory": _SlowCommit})
    assert shared.connect(quiet=True)
    threads, per_thread = 8, 40
    errors: list[BaseException] = []
    poison_raised: list[int] = []
    start = threading.Barrier(threads)

    def work(t: int) -> None:
        start.wait()
        for i in range(per_thread):
            if i % 5 == 4:
                try:
                    shared.site_crawl.upsert_site_crawl({"website": f"bad-{t}-{i}.de",
                                              "signal_score": 2 ** 40})
                except Exception:
                    poison_raised.append(1)
                continue
            try:
                shared.site_crawl.upsert_site_crawl({"website": f"site-{t}-{i}.de",
                                          "content_hash": "h", "status": "ok"})
            except Exception as exc:  # pragma: no cover - the failure mode
                errors.append(exc)

    pool = [threading.Thread(target=work, args=(t,)) for t in range(threads)]
    for thread in pool:
        thread.start()
    for thread in pool:
        thread.join()
    shared.disconnect()

    assert errors == []
    assert len(poison_raised) == threads * (per_thread // 5)
    conn = psycopg2.connect(**wz_database)
    cur = conn.cursor()
    cur.execute("SELECT count(*) FROM site_crawl_cache WHERE website LIKE 'site-%'")
    stored = cur.fetchone()[0]
    conn.close()
    assert stored == threads * (per_thread - per_thread // 5)


# =========================================================================
# 9. Streaming assignments
# =========================================================================

class TestIterAssignments:
    @staticmethod
    def _seed(db) -> list[int]:
        run = _run(db, published=True)
        ids = [_company(db, f"s{i}.de") for i in range(4)]
        ids.append(_company(db, "s0.de"))
        WzStore(db).store_wz_results(run, [_coded("s0.de", "70.20.0", "62.01.0", "43.21.0", "47.11.0"),
                                  _coded("s1.de", "43.21.0"), _refused("s2.de")])
        return ids

    def test_chunks_cover_every_classified_company(self, db, wz):
        ids = self._seed(db)
        chunks = list(wz.iter_wz_assignments(chunk_size=2))
        assert [len(chunk) for chunk in chunks] == [2, 2]
        rows = sorted((row for chunk in chunks for row in chunk), key=lambda r: r[0])
        assert rows == [
            (ids[0], "70.20.0", "62.01.0", "43.21.0", "47.11.0"),
            (ids[1], "43.21.0", None, None, None),
            (ids[2], None, None, None, None),
            (ids[4], "70.20.0", "62.01.0", "43.21.0", "47.11.0"),
        ]
        idle = psycopg2.extensions.TRANSACTION_STATUS_IDLE
        assert db.conn.get_transaction_status() == idle

    def test_stopping_early_rolls_back_and_closes_the_cursor(self, db, wz):
        self._seed(db)
        stream = wz.iter_wz_assignments(chunk_size=1)
        assert len(next(stream)) == 1
        assert _rows_in_transaction(db) == 1  # the open server-side cursor
        stream.close()
        idle = psycopg2.extensions.TRANSACTION_STATUS_IDLE
        assert db.conn.get_transaction_status() == idle
        assert _rows(db, "SELECT count(*) FROM pg_cursors") == [(0,)]

    def test_chunk_size_must_be_positive(self, db, wz):
        with pytest.raises(ValueError):
            next(wz.iter_wz_assignments(chunk_size=0))


def _rows_in_transaction(db) -> int:
    """Count this session's open cursors without ending its transaction."""
    cur = db.conn.cursor()
    cur.execute("SELECT count(*) FROM pg_cursors")
    count = cur.fetchone()[0]
    cur.close()
    return count


# =========================================================================
# 10. Interrupts (BaseException) roll back
# =========================================================================

class _Interrupt(BaseException):
    """Stands in for KeyboardInterrupt without stopping pytest."""


class TestInterrupts:
    IDLE = psycopg2.extensions.TRANSACTION_STATUS_IDLE

    def test_an_interrupted_store_leaves_nothing_behind(
        self, db, wz, wz_database, monkeypatch
    ):
        """Interrupted between the result upsert and the codes insert.

        Catching only Exception left that transaction open, still holding the
        pointer lock, and the next unrelated commit (finish_wz_run) persisted
        a coded result with no codes and no pointer.
        """
        run = _run(db, published=True)
        real = psycopg2.extras.execute_values
        calls: list[int] = []

        def interrupted(*args, **kwargs):
            calls.append(1)
            if len(calls) == 2:  # the codes insert
                raise _Interrupt()
            return real(*args, **kwargs)

        monkeypatch.setattr(psycopg2.extras, "execute_values", interrupted)
        with pytest.raises(_Interrupt):
            wz.store_wz_results(run, [_coded("a.de")])
        monkeypatch.undo()
        assert db.conn.get_transaction_status() == self.IDLE

        other = psycopg2.connect(**wz_database)
        try:
            cur = other.cursor()
            cur.execute("SELECT pg_try_advisory_xact_lock(%s)",
                        (WzStore._WZ_POINTER_LOCK,))
            assert cur.fetchone()[0] is True  # the pointer lock is free
        finally:
            other.close()
        wz.finish_wz_run(run, "stopped")
        assert _rows(db, "SELECT count(*) FROM wz_site_results") == [(0,)]

    def test_an_interrupted_read_ends_its_transaction(self, db, wz, monkeypatch):
        import database.wz.base as manager_module

        class _InterruptedCursor(psycopg2.extras.RealDictCursor):
            def fetchall(self):
                raise _Interrupt()

        _run(db)
        monkeypatch.setattr(manager_module, "RealDictCursor", _InterruptedCursor)
        with pytest.raises(_Interrupt):
            wz.list_wz_runs()
        assert db.conn.get_transaction_status() == self.IDLE

# =========================================================================
# Selections (the pipeline's view of the AI Enricher filter)
# =========================================================================

def _place(db, website: str, **fields) -> None:
    """Set plz / country / junk_website on a website's companies."""
    cur = db.conn.cursor()
    for column, value in fields.items():
        cur.execute(f"UPDATE companies SET {column} = %s WHERE website = %s",
                    (value, website))
    db.conn.commit()
    cur.close()


class TestSelection:
    def test_filter_junk_and_sample_narrow_the_selection(self, db, wz):
        from enrichment.wz_classifier.selection import WZSelection

        for site, source in (("a.de", "overture"), ("b.de", "osm"),
                             ("c.de", "overture"), ("j.de", "overture")):
            _company(db, site, source=source)
        _place(db, "a.de", plz="10115", country="DE")
        _place(db, "b.de", plz="10115", country="DE")
        _place(db, "c.de", plz="20095", country="AT")
        _place(db, "j.de", plz="10115", junk_website=True)

        everything = WZSelection()
        assert wz.count_wz_selection(everything)["websites"] == 3  # no j.de
        by_plz = WZSelection.from_filter(plz=["10115"])
        assert wz.count_wz_selection(by_plz)["websites"] == 2
        by_source = WZSelection.from_filter(sources=["over%"], countries=["de"])
        assert wz.count_wz_selection(by_source)["websites"] == 1
        sample = WZSelection(websites=("c.de", "j.de", "x.de"))
        assert wz.count_wz_selection(sample)["websites"] == 1
        with pytest.raises(ValueError):
            WZSelection(scope="all")

    def test_next_uncrawled_follows_the_sample_hash_order(self, db, wz):
        from enrichment.wz_classifier.batch import rank_key
        from enrichment.wz_classifier.selection import WZSelection

        sites = [f"s{i}.de" for i in range(8)]
        for site in sites:
            _company(db, site, source="overture")
        _crawl(db, sites[0])
        expected = sorted(sites[1:], key=lambda w: (rank_key(w, 7), w))
        assert wz.next_wz_uncrawled(WZSelection(), 3, seed=7) == expected[:3]
        assert wz.next_wz_uncrawled(WZSelection(), 100, seed=7) == expected

    def test_dead_sites_are_offered_once_per_pass(self, db, wz):
        from datetime import timedelta

        from enrichment.wz_classifier.selection import WZSelection

        for site in ("d1.de", "d2.de", "ok.de"):
            _company(db, site, source="overture")
        _crawl(db, "d1.de", status="dead")
        _crawl(db, "d2.de", status="dead")
        _crawl(db, "ok.de")
        started = wz.wz_clock() + timedelta(seconds=1)
        assert wz.get_wz_dead_websites(WZSelection(), started, 10) == [
            "d1.de", "d2.de"]
        time.sleep(1.2)
        _crawl(db, "d1.de", status="dead")  # retried, still dead
        assert wz.get_wz_dead_websites(WZSelection(), started, 10) == ["d2.de"]

    def test_queues_leave_out_what_is_done_or_in_flight(self, db, wz):
        from enrichment.wz_classifier.selection import WZSelection

        run = _run(db, published=True)
        for site in ("q1.de", "q2.de", "q3.de", "q4.de"):
            _company(db, site, source="overture")
            _crawl(db, site)
        wz.store_wz_results(run, [_coded("q1.de")])
        wz.create_wz_batch_job(run, "job-1", [{
            "website": "q2.de", "request_key": "k1", "is_primary": True,
            "content_hash": "h1", "language": "de", "score_margin": 0.1,
            "candidates": [["01.11.0", 0.5]]}])
        selection = WZSelection()
        assert wz.get_wz_selection_queue(selection, run, 10) == ["q3.de", "q4.de"]
        assert wz.get_wz_selection_queue(selection, run, 1) == ["q3.de"]
        assert wz.get_wz_selection_contacts_queue(selection, run, 10) == ["q1.de"]
        wz.store_wz_contacts(run, [{
            "website": "q1.de", "content_hash": "h1", "outcome": "read",
            "contacts": {"status": "ok", "content_hash": "h1",
                         "ceo_name": "Anna Alt"}}])
        assert wz.get_wz_selection_contacts_queue(selection, run, 10) == []
        counts = wz.count_wz_selection(selection, run)
        assert (counts["crawled_ok"], counts["classified"], counts["contacts"]) == (
            4, 1, 1)

    def test_applied_contacts_are_marked_and_a_new_read_clears_the_mark(self, db, wz):
        run = _run(db, published=True)
        _company(db, "m.de", source="overture")
        _crawl(db, "m.de")
        wz.store_wz_results(run, [_coded("m.de")])
        read = {"website": "m.de", "content_hash": "h1", "outcome": "read",
                "contacts": {"status": "ok", "content_hash": "h1"}}
        wz.store_wz_contacts(run, [read])
        assert [w for w, _ in wz.get_wz_run_contacts(run, pending_only=True)] == [
            "m.de"]
        assert wz.mark_wz_contacts_applied(run, ["m.de"]) == 1
        assert wz.get_wz_run_contacts(run, pending_only=True) == []
        assert len(wz.get_wz_run_contacts(run)) == 1
        wz.store_wz_contacts(run, [read])  # read again: applied again
        assert len(wz.get_wz_run_contacts(run, pending_only=True)) == 1


    def test_contacts_are_not_read_where_every_company_has_ceo_and_email(self, db, wz):
        from enrichment.wz_classifier.selection import WZSelection

        run = _run(db, published=True)
        for site in ("full.de", "half.de", "none.de"):
            _company(db, site, source="overture", ceo_name="Anna Alt")
            _crawl(db, site)
        _company(db, "half.de", source="overture", ceo_name="unavailable")
        _place(db, "full.de", email="info@full.de")
        _place(db, "half.de", email="info@half.de")
        wz.store_wz_results(run, [_coded(s) for s in ("full.de", "half.de", "none.de")])

        sites = ["full.de", "half.de", "none.de"]
        assert wz.get_wz_selection_contacts_queue(WZSelection(), run, 10) == [
            "half.de", "none.de"]  # half.de: one company lacks a CEO
        assert [r["website"] for r in wz.get_wz_contacts_queue(sites, run)] == [
            "half.de", "none.de"]


# =========================================================================
# The WZ analysis service row (enrichment.wz_classifier.service)
# =========================================================================

class TestWZService:
    """The one-row table app and service talk through."""

    SELECTION = {"scope": "all_sites", "countries": ["DE"], "industries": [],
                 "sources": [], "plz": [], "websites": None}

    def test_no_row_until_the_app_asks(self, db, wz):
        assert wz.get_wz_service() is None

    def test_a_request_starts_spending_from_zero(self, db, wz):
        wz.request_wz_service(self.SELECTION, 40.0, "short")
        wz.report_wz_service(state="running", spent_usd=12.5, companies_updated=300,
                             snapshot={"phase": "crawl", "crawled": 10})
        service = wz.get_wz_service()
        assert (service["desired"], service["judge_profile"]) == ("run", "short")
        assert service["selection"] == self.SELECTION
        assert (service["budget_usd"], service["spent_usd"]) == (40.0, 12.5)
        assert service["snapshot"] == {"phase": "crawl", "crawled": 10}
        assert 0 <= service["heartbeat_age_s"] < 60
        wz.request_wz_service(self.SELECTION, 10.0, "standard")
        again = wz.get_wz_service()
        assert (again["spent_usd"], again["budget_usd"]) == (0.0, 10.0)
        assert again["companies_updated"] == 300  # cumulative for the app

    def test_desired_switches_between_run_and_stop(self, db, wz):
        wz.request_wz_service(self.SELECTION, 5.0, "standard")
        wz.set_wz_service_desired("stop")
        assert wz.get_wz_service()["desired"] == "stop"
        wz.set_wz_service_desired("run")
        assert wz.get_wz_service()["desired"] == "run"
        with pytest.raises(ValueError):
            wz.set_wz_service_desired("pause")

    def test_report_refuses_unknown_columns_and_states(self, db, wz):
        wz.request_wz_service(self.SELECTION, 5.0, "standard")
        with pytest.raises(ValueError, match="not reported"):
            wz.report_wz_service(desired="run")
        with pytest.raises(ValueError, match="state"):
            wz.report_wz_service(state="sleeping")
        wz.report_wz_service(state="restarting")  # a code update in progress
        assert wz.get_wz_service()["state"] == "restarting"

    def test_one_service_per_database_and_the_app_sees_it(self, db, wz, wz_database):
        wz.request_wz_service(self.SELECTION, 5.0, "standard")
        assert wz.get_wz_service()["alive"] is False
        service = Database(dict(wz_database))
        other = Database(dict(wz_database))
        assert service.connect(quiet=True) and other.connect(quiet=True)
        try:
            assert WzStore(service).try_lock_wz_service()
            assert not WzStore(other).try_lock_wz_service()
            assert wz.get_wz_service()["alive"] is True
        finally:
            service.disconnect()  # a crashed service frees the lock too
            other.disconnect()
        # The advisory lock belongs to the server backend, not the socket:
        # close() only sends Terminate, and the backend exits (and releases the
        # lock) a moment later, on its own. Wait for it, a few seconds at most.
        deadline = time.monotonic() + 5.0
        while wz.get_wz_service()["alive"] and time.monotonic() < deadline:
            time.sleep(0.05)
        assert wz.get_wz_service()["alive"] is False, (
            "the service lock was still held 5 s after its connection closed")



# =========================================================================
# Four codes per verdict (one primary + three secondary, since V4)
# =========================================================================

class TestFourCodes:
    """V4 gives up to three secondary codes; storage must take all four."""

    def test_a_verdict_with_four_codes_is_stored(self, db, wz):
        run = _run(db, published=True)
        wz.store_wz_results(run, [_coded("four.de", "45.20.1", "47.81.1",
                                         "95.31.2", "77.11.1")])
        _company(db, "four.de")
        (row,) = (r for chunk in wz.iter_wz_assignments() for r in chunk)
        assert row[1:] == ("45.20.1", "47.81.1", "95.31.2", "77.11.1")

    def test_five_codes_are_refused(self, db, wz):
        run = _run(db)
        with pytest.raises(ValueError, match="1 to 4 codes"):
            wz.store_wz_results(run, [_coded("five.de", "45.20.1", "47.81.1",
                                             "95.31.2", "77.11.1", "45.32.0")])

    def test_an_older_table_gets_the_wider_rank_check(self, db, wz):
        cur = db.conn.cursor()
        cur.execute("ALTER TABLE wz_site_codes DROP CONSTRAINT wz_site_codes_rank_check, "
                    "ADD CONSTRAINT wz_site_codes_rank_check CHECK (rank BETWEEN 1 AND 3)")
        db.conn.commit()
        cur.close()
        assert not wz.wz_tables_exist(with_added_columns=True)  # writers need it
        create(db.conn, "WZ_RANK_CHECK_DDL")  # what the baseline revision runs
        assert wz.wz_tables_exist(with_added_columns=True)
        run = _run(db)
        wz.store_wz_results(run, [_coded("four.de", "45.20.1", "47.81.1",
                                         "95.31.2", "77.11.1")])
