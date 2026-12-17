"""``FilterDataRepository`` (``db.filter_data``) on real PostgreSQL, no facade.

At least one test per public method; the sent-history readers are checked on
both paths (``sent_log`` and the per-profile UNION fallback). The full parity
suite over a larger fixture is test_sent_log.py.
"""

from __future__ import annotations

from datetime import datetime

import pytest

pytest.importorskip("psycopg2")

from test.repo_helpers import PROFILE_A, PROFILE_B, add_company, query  # noqa: E402

SITE = "https://muster.example.de"


@pytest.fixture()
def db(pg_core_db):
    """Profiles A and B, companies 1-3; 1 has a ready contact form."""
    for profile in (PROFILE_A, PROFILE_B):
        pg_core_db.profile_tables.ensure_profile_tables(profile)
    add_company(pg_core_db, email="info@muster.example.de", website=SITE, plz="10115",
                city="Berlin", ceo_name="Erika Muster")
    add_company(pg_core_db, "Junk GmbH", junk_website=True)
    add_company(pg_core_db, "Dritte GmbH")
    query(pg_core_db, "INSERT INTO contact_forms (company_id, website, status) "
                      "VALUES (1, %s, 'ready')", (SITE,))
    return pg_core_db


def _send(db, company_id: int, profile: str) -> None:
    db.sending.mark_email_sent(company_id, "a@example.de", "X", "sent_1", profile_name=profile)


def _both_paths(db, load, *args):
    """Return ``load(*args)`` via sent_log and via the per-profile UNION."""
    db.sent_log._ok = True
    fast = load(*args)
    db.sent_log._ok = False
    legacy = load(*args)
    db.sent_log._ok = True
    return fast, legacy


class TestCompanyLoads:
    def test_records(self, db) -> None:
        records = db.filter_data.load_filter_data()
        assert sorted(records) == [1, 2, 3]
        first = records[1]
        assert (first.email, first.ceo_name, first.has_form_ready) == (
            "info@muster.example.de", "Erika Muster", True,
        )
        assert first.address_key == "10115|berlin|"
        assert records[2].junk and not records[3].has_form_ready

    def test_columnar_store(self, db) -> None:
        store = db.filter_data.load_filter_data_columnar()
        assert store.n == 3
        rows = store.rows_for_ids([1, 2])
        assert bool(store.has_form[rows[0]]) and not bool(store.has_form[rows[1]])


class TestSentHistory:
    def test_this_profile_on_both_paths(self, db) -> None:
        _send(db, 1, PROFILE_A)
        _send(db, 2, PROFILE_B)
        db.forms.mark_form_result_atomic(3, "sent", profile_name=PROFILE_A)
        fast, legacy = _both_paths(db, db.filter_data.load_sent_history, PROFILE_A)
        assert fast == legacy
        assert sorted(fast) == [1, 3]
        assert all(isinstance(value, datetime) for value in fast.values())

    def test_all_profiles_on_both_paths(self, db) -> None:
        _send(db, 1, PROFILE_A)
        _send(db, 2, PROFILE_B)
        fast, legacy = _both_paths(db, db.filter_data.load_sent_history_all_profiles)
        assert fast == legacy
        assert sorted(fast) == [1, 2]

    def test_unknown_profile_is_empty(self, db) -> None:
        unknown = "cccccccc-1111-2222-3333-000000000003"
        assert _both_paths(db, db.filter_data.load_sent_history, unknown) == ({}, {})


class TestStoreWatermark:
    def test_moves_with_every_source(self, db) -> None:
        first = db.filter_data.get_store_watermark()
        assert first is not None and len(first) == 5
        assert db.filter_data.get_store_watermark() == first
        query(db, "UPDATE companies SET name = 'Umbenannt' WHERE id = 3")
        second = db.filter_data.get_store_watermark()
        assert second != first
        query(db, "UPDATE contact_forms SET status = 'captcha'")
        assert db.filter_data.get_store_watermark() != second
