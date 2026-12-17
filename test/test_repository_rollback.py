"""A query that fails rolls its transaction back, in every repository.

PostgreSQL refuses every later statement on a connection whose transaction
failed ("current transaction is aborted") until it is rolled back. These
methods reach ``rollback()`` through ``Database.connection``;
the PostgreSQL tests only take their happy paths.

No server: a real ``Database`` holds a stand-in connection whose cursor
fails on every statement and that counts its rollbacks. Whether a method
then returns its fallback or re-raises is its own contract and not checked
here; the rollback is.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest

from database.app_data_cache import AppDataCache
from database.connection import Database
from database.wz.store import WzStore


class _ServerGone(Exception):
    """What the stand-in cursor raises on every statement."""


class _Cursor:
    """Fails on every statement; works as a context manager."""

    rowcount = 0

    def execute(self, *_args: object, **_kwargs: object) -> None:
        raise _ServerGone("server closed the connection unexpectedly")

    def executemany(self, *_args: object, **_kwargs: object) -> None:
        raise _ServerGone("server closed the connection unexpectedly")

    @property
    def connection(self) -> None:
        """Read by ``psycopg2.extras.execute_values`` before its statement."""
        raise _ServerGone("server closed the connection unexpectedly")

    def close(self) -> None:
        pass

    def __enter__(self) -> _Cursor:
        return self

    def __exit__(self, *_exc: object) -> bool:
        return False


class _Connection:
    """Counts rollbacks and commits; its cursors always fail."""

    closed = 0
    autocommit = False

    def __init__(self) -> None:
        self.rollbacks = 0
        self.commits = 0

    def cursor(self, *_args: object, **_kwargs: object) -> _Cursor:
        return _Cursor()

    def rollback(self) -> None:
        self.rollbacks += 1

    def commit(self) -> None:
        self.commits += 1


def _database() -> tuple[Database, _Connection]:
    """A real Database on the failing stand-in connection."""
    db = Database({"host": "db.invalid"})
    conn = _Connection()
    db.conn = conn  # the stand-in plays psycopg2's connection
    return db, conn


CALLS: dict[str, Callable[[Database], Any]] = {
    "companies.find_existing_companies":
        lambda db: db.companies.find_existing_companies(["firma.example"], ["info@firma.example"]),
    "companies.insert_email_lead":
        lambda db: db.companies.insert_email_lead({"name": "Muster GmbH", "source": "import",
                                                   "email": "info@firma.example"}),
    "companies.get_company_sources": lambda db: db.companies.get_company_sources([1]),
    "companies.replace_company_sources":
        lambda db: db.companies.replace_company_sources([(1, "osm", "import")]),
    "companies.update_company_name_from_impressum":
        lambda db: db.companies.update_company_name_from_impressum(
            1, "Muster GmbH", ["firma.example"]),
    "companies.get_companies_by_ids": lambda db: db.companies.get_companies_by_ids([1]),
    "companies.find_companies_by_domains":
        lambda db: db.companies.find_companies_by_domains(["firma.example"]),
    "discovery.create_discovery_run":
        lambda db: db.discovery.create_discovery_run("Bäckerei", "tag", 5, "model"),
    "discovery.finish_discovery_run":
        lambda db: db.discovery.finish_discovery_run(1, "done", {}),
    "discovery.insert_discovery_company":
        lambda db: db.discovery.insert_discovery_company("Muster GmbH", "firma.example", "tag"),
    "discovery.save_discovery_candidate":
        lambda db: db.discovery.save_discovery_candidate(1, {"name": "Muster GmbH"}),
    "discovery.get_discovery_candidates": lambda db: db.discovery.get_discovery_candidates(1),
    "discovery.set_discovery_candidates_approved":
        lambda db: db.discovery.set_discovery_candidates_approved([1], True),
    "discovery.delete_discovery_company": lambda db: db.discovery.delete_discovery_company(1),
    "enrichment.get_companies_for_enrichment_validation":
        lambda db: db.enrichment.get_companies_for_enrichment_validation(),
    "enrichment.save_company_final_url":
        lambda db: db.enrichment.save_company_final_url("firma.example",
                                                        "https://firma.example/"),
    "enrichment.update_company_unified_enrichment":
        lambda db: db.enrichment.update_company_unified_enrichment(
            "firma.example", {"email": "info@firma.example"}),
    "filter_data.load_filter_data": lambda db: db.filter_data.load_filter_data(),
    "filter_data.load_filter_data_columnar": lambda db: db.filter_data.load_filter_data_columnar(),
    "filter_data.load_sent_history": lambda db: db.filter_data.load_sent_history("uuid-1"),
    "filter_data.load_sent_history_all_profiles":
        lambda db: db.filter_data.load_sent_history_all_profiles(),
    "followups.create_scheduled_followup":
        lambda db: db.followups.create_scheduled_followup(1, "uuid-1", "Profil", "2026-12-12"),
    "followups.update_scheduled_followup":
        lambda db: db.followups.update_scheduled_followup(1, status="done"),
    "followups.delete_scheduled_followup": lambda db: db.followups.delete_scheduled_followup(1),
    "followups.cancel_pending_scheduled_followups":
        lambda db: db.followups.cancel_pending_scheduled_followups(),
    "forms.mark_form_result_atomic": lambda db: db.forms.mark_form_result_atomic(1, "sent"),
    "forms.get_contact_forms_stats": lambda db: db.forms.get_contact_forms_stats(),
    "forms.upsert_contact_form_for_website":
        lambda db: db.forms.upsert_contact_form_for_website("firma.example", {}),
    "scheduled.create_scheduled_campaign":
        lambda db: db.scheduled.create_scheduled_campaign(
            "uuid-1", "Profil", "Lauf", "2026-12-12", "09:00", "17:00"),
    "scheduled.update_scheduled_campaign":
        lambda db: db.scheduled.update_scheduled_campaign(1, name="Lauf"),
    "scheduled.delete_scheduled_campaign": lambda db: db.scheduled.delete_scheduled_campaign(1),
    "scheduled.add_companies_to_scheduled_campaign":
        lambda db: db.scheduled.add_companies_to_scheduled_campaign(1, [1]),
    "scheduled.replace_reserved_companies":
        lambda db: db.scheduled.replace_reserved_companies(1, [1]),
    "scheduled.update_scheduled_company_status":
        lambda db: db.scheduled.update_scheduled_company_status(1, 1, "sent"),
    "scheduled.release_scheduled_company":
        lambda db: db.scheduled.release_scheduled_company(1, 1),
    "scheduled.release_test_campaign": lambda db: db.scheduled.release_test_campaign(1),
    "scheduled.block_scheduled_company": lambda db: db.scheduled.block_scheduled_company(1, 1),
    "sending.clear_ki_text_failures": lambda db: db.sending.clear_ki_text_failures("uuid-1", 1),
    "sending.update_email_status": lambda db: db.sending.update_email_status(1, "bounced"),
    "sending.mark_followup_sent":
        lambda db: db.sending.mark_followup_sent(
            1, "info@firma.example", "Muster GmbH", "<b@x>", "<a@x>", "02.11.2026", "16.11.2026"),
    "sending.delete_sends_to_recipient":
        lambda db: db.sending.delete_sends_to_recipient("info@firma.example"),
    "stats.increment_stat_today": lambda db: db.stats.increment_stat_today("sent"),
    "stats.get_sent_counts_by_profile": lambda db: db.stats.get_sent_counts_by_profile(),
    "stats.get_reply_counts_by_profile": lambda db: db.stats.get_reply_counts_by_profile(),
    "stats.get_scheduled_counts_by_profile": lambda db: db.stats.get_scheduled_counts_by_profile(),
    "stats.get_cross_profile_dashboard_stats":
        lambda db: db.stats.get_cross_profile_dashboard_stats(),
    "sent_log.available": lambda db: db.sent_log.available(),
    "profile_tables.ensure_profile_tables":
        lambda db: db.profile_tables.ensure_profile_tables("uuid-1"),
    "profile_tables._ensure_first_sent_at":
        lambda db: db.profile_tables._ensure_first_sent_at("emails_sent_uuid_1"),
    "wz.mark_wz_contacts_applied":
        lambda db: WzStore(db).mark_wz_contacts_applied(1, ["firma.example"]),
    "wz.try_lock_wz_run": lambda db: WzStore(db).try_lock_wz_run("default"),
}


@pytest.mark.parametrize("call", CALLS.values(), ids=CALLS.keys())
def test_a_failed_query_is_rolled_back(call: Callable[[Database], Any]):
    db, conn = _database()
    try:
        call(db)
    except _ServerGone:
        pass  # re-raising after the rollback is the method's own contract
    assert conn.rollbacks >= 1
    assert conn.commits == 0


def test_the_cache_loads_each_kind_once_through_the_repository():
    """AppDataCache reads companies and both sent histories on a miss only."""
    loads: list[str] = []

    class _FilterData:
        def load_filter_data(self) -> dict:
            loads.append("companies")
            return {1: "firm"}

        def load_sent_history(self, profile_id: str) -> dict:
            loads.append(f"sent:{profile_id}")
            return {1: "sent"}

        def load_sent_history_all_profiles(self) -> dict:
            loads.append("sent:all")
            return {2: "sent"}

    db = type("_Db", (), {"filter_data": _FilterData()})()
    cache = AppDataCache()
    for _ in range(2):
        assert cache.get_companies(db) == {1: "firm"}
        assert cache.get_sent_history(db, "uuid-1") == {1: "sent"}
        assert cache.get_sent_history_all_profiles(db) == {2: "sent"}
    assert loads == ["companies", "sent:uuid-1", "sent:all"]
