"""``DiscoveryRepository`` (``db.discovery``) on real PostgreSQL, no facade.

At least one test per public method; until now discovery had no real-PG
test at all. All firms and domains are synthetic.
"""

from __future__ import annotations

import pytest

pytest.importorskip("psycopg2")

from database.profile_tables import table_name  # noqa: E402 - after the importorskip
from test.repo_helpers import PROFILE_A, add_company, query  # noqa: E402

TAG = "discovery:pumpen"


@pytest.fixture()
def db(pg_core_db):
    """A plain Database without discovery runs or companies."""
    return pg_core_db


def _run(db) -> int:
    """Create one run for the ``pumpen`` query and return its id."""
    return db.discovery.create_discovery_run(
        "Pumpen", TAG, 10, "test-model", profile_id=PROFILE_A, refined_query="Kreiselpumpen",
    )


def _candidate(db, run_id: int, domain: str, company_id: int | None = None, **extra) -> int:
    """Save one candidate of *run_id* and return its id."""
    return db.discovery.save_discovery_candidate(run_id, {
        "name": domain.split(".")[0].title(), "url": f"https://{domain}",
        "domain": domain, "company_id": company_id, **extra,
    })


class TestRuns:
    def test_create_finish_and_list(self, db) -> None:
        first = _run(db)
        second = _run(db)
        db.discovery.finish_discovery_run(first, "done", {
            "candidates_returned": 4, "saved_count": 2, "rejected_count": 1,
            "tokens_in": 100, "tokens_out": 50, "llm_calls": 2,
        })
        runs = db.discovery.get_discovery_runs()
        assert [run["id"] for run in runs] == [second, first]
        done = runs[1]
        assert (done["status"], done["saved_count"], done["refined_query"]) == (
            "done", 2, "Kreiselpumpen",
        )
        assert done["completed_at"] is not None
        assert runs[0]["status"] == "running"
        assert [run["id"] for run in db.discovery.get_discovery_runs(limit=1)] == [second]


class TestCandidates:
    def test_insert_company_and_read_candidates_with_company_data(self, db) -> None:
        run_id = _run(db)
        company_id = db.discovery.insert_discovery_company(
            "Pumpen GmbH", "https://pumpen.example.de", TAG
        )
        assert query(db, "SELECT name, source FROM companies") == [("Pumpen GmbH", TAG)]
        query(db, "UPDATE companies SET email = 'info@pumpen.example.de' WHERE id = %s",
              (company_id,))
        saved = _candidate(db, run_id, "pumpen.example.de", company_id)
        rejected = _candidate(db, run_id, "shop.example.de", status="rejected",
                              reject_reason="shop")
        assert _candidate(db, run_id, "pumpen.example.de") == 0  # duplicate domain in the run

        rows = db.discovery.get_discovery_candidates(run_id)
        assert [row["id"] for row in rows] == [saved, rejected]
        assert (rows[0]["company_name"], rows[0]["email"], rows[0]["approved"]) == (
            "Pumpen GmbH", "info@pumpen.example.de", True,
        )
        assert (rows[1]["status"], rows[1]["reject_reason"], rows[1]["company_id"]) == (
            "rejected", "shop", None,
        )

    def test_set_approved(self, db) -> None:
        run_id = _run(db)
        first = _candidate(db, run_id, "a.example.de")
        second = _candidate(db, run_id, "b.example.de")
        assert db.discovery.set_discovery_candidates_approved([first, second], False) == 2
        assert db.discovery.set_discovery_candidates_approved([], True) == 0
        assert query(db, "SELECT approved FROM discovery_candidates ORDER BY id") == [
            (False,), (False,),
        ]


class TestDeleteDiscoveryCompany:
    def test_deletes_a_company_the_run_created(self, db) -> None:
        run_id = _run(db)
        company_id = db.discovery.insert_discovery_company("Neu", "https://neu.example.de", TAG)
        candidate = _candidate(db, run_id, "neu.example.de", company_id)
        assert db.discovery.delete_discovery_company(candidate) == "deleted"
        assert query(db, "SELECT COUNT(*) FROM companies") == [(0,)]
        assert query(db, "SELECT company_id, approved, status FROM discovery_candidates") == [
            (None, False, "deleted")
        ]

    def test_keeps_a_company_from_another_source(self, db) -> None:
        run_id = _run(db)
        existing = add_company(db, source="osm")
        candidate = _candidate(db, run_id, "muster.example.de", existing)
        assert db.discovery.delete_discovery_company(candidate) == "kept"
        assert query(db, "SELECT COUNT(*) FROM companies") == [(1,)]

    def test_keeps_a_contacted_company(self, db) -> None:
        db.profile_tables.ensure_profile_tables(PROFILE_A)
        run_id = _run(db)
        company_id = db.discovery.insert_discovery_company("Neu", "https://neu.example.de", TAG)
        candidate = _candidate(db, run_id, "neu.example.de", company_id)
        query(db, f"INSERT INTO {table_name('contact_forms_sent', PROFILE_A)} "
                  "(company_id, status) VALUES (%s, 'sent')", (company_id,))
        assert db.discovery.delete_discovery_company(candidate) == "kept"
        assert query(db, "SELECT COUNT(*) FROM companies") == [(1,)]

    def test_candidate_without_company_is_kept(self, db) -> None:
        candidate = _candidate(db, _run(db), "leer.example.de")
        assert db.discovery.delete_discovery_company(candidate) == "kept"
        assert db.discovery.delete_discovery_company(999) == "kept"
