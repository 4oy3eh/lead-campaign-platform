"""``StatsRepository`` (``db.stats``) on real PostgreSQL, no facade.

At least one test per public method. Fixture: profiles A and B, companies
1-3. Profile A today: a delivered email to 1, a failed one to 2, an answered
one (``in_process``) to 3, a sent and a failed form; profile B: one
delivered email to 1.
"""

from __future__ import annotations

import pytest

pytest.importorskip("psycopg2")

from database.profile_tables import suffix, table_name  # noqa: E402 - after the importorskip
from test.repo_helpers import PROFILE_A, PROFILE_B, add_company, query  # noqa: E402

UNKNOWN = "cccccccc-1111-2222-3333-000000000003"


@pytest.fixture()
def db(pg_core_db):
    """The fixture described in the module docstring."""
    for profile in (PROFILE_A, PROFILE_B):
        pg_core_db.profile_tables.ensure_profile_tables(profile)
    add_company(pg_core_db, city="Berlin")
    add_company(pg_core_db, "Zweite GmbH", city="Hamburg", website="https://zwei.example.de")
    add_company(pg_core_db, "Dritte GmbH")
    send = pg_core_db.sending.mark_email_sent
    send(1, "a@example.de", "A", "sent_1", profile_name=PROFILE_A)
    send(2, "b@example.de", "B", "failed", error_message="550 unknown", profile_name=PROFILE_A)
    answered = send(3, "c@example.de", "C", "sent_1", profile_name=PROFILE_A)
    pg_core_db.sending.update_email_status(answered, "in_process", profile_name=PROFILE_A)
    send(1, "a@example.de", "A", "sent_2", profile_name=PROFILE_B)
    pg_core_db.forms.mark_form_result_atomic(1, "sent", profile_name=PROFILE_A)
    pg_core_db.forms.mark_form_result_atomic(2, "failed", "timeout", profile_name=PROFILE_A)
    return pg_core_db


class TestAppStats:
    def test_increment_and_read_today(self, db) -> None:
        assert db.stats.get_stat_today("gemini_wait_seconds") == 0
        db.stats.increment_stat_today("gemini_wait_seconds", 5)
        db.stats.increment_stat_today("gemini_wait_seconds")
        assert db.stats.get_stat_today("gemini_wait_seconds") == 6


class TestOverviewCounts:
    def test_sent_and_reply_counts_by_profile(self, db) -> None:
        assert db.stats.get_sent_counts_by_profile() == {
            suffix(PROFILE_A): 3, suffix(PROFILE_B): 1,
        }
        assert db.stats.get_reply_counts_by_profile() == {
            suffix(PROFILE_A): (1, 1), suffix(PROFILE_B): (1, 0),
        }

    def test_scheduled_counts_by_profile(self, db) -> None:
        campaign = db.scheduled.create_scheduled_campaign(
            PROFILE_A, "Firma A", "Plan", "2099-01-01", "09:00", "17:00"
        )
        db.scheduled.add_companies_to_scheduled_campaign(campaign, [1, 2])
        assert db.stats.get_scheduled_counts_by_profile() == {PROFILE_A: 2}

    def test_without_sent_log_the_overview_is_empty(self, db) -> None:
        db.sent_log._ok = False
        assert db.stats.get_sent_counts_by_profile() == {}
        assert db.stats.get_reply_counts_by_profile() == {}
        assert db.stats.get_cross_profile_dashboard_stats() is None


class TestPerProfileDashboard:
    def test_counts(self, db) -> None:
        assert db.stats.count_emails_sent_today(PROFILE_A) == 3
        assert db.stats.get_email_outcomes_today(PROFILE_A) == {"success": 2, "total": 3}
        assert db.stats.count_active_conversations(PROFILE_A) == 1
        assert db.stats.count_emails_sent(PROFILE_A) == 2
        assert db.stats.count_forms_sent(PROFILE_A) == 1
        assert db.stats.get_email_outcomes(PROFILE_A, 30) == {"success": 2, "failed": 1}

    def test_daily_counts(self, db) -> None:
        query(db, f"UPDATE {table_name('emails_sent', PROFILE_A)} "
                  "SET sent_at = NOW() - INTERVAL '3 days' WHERE company_id = 3")
        query(db, f"UPDATE {table_name('emails_sent', PROFILE_A)} "
                  "SET sent_at = NOW() - INTERVAL '20 days' WHERE company_id = 2")
        rows = db.stats.get_daily_email_counts(PROFILE_A, 7)
        assert [row["count"] for row in rows] == [1, 1]
        assert rows[0]["date"] > rows[1]["date"]

    def test_failed_today(self, db) -> None:
        emails = db.stats.get_failed_emails_today(PROFILE_A)
        assert [(row["recipient_email"], row["company_name"], row["city"],
                 row["error_message"]) for row in emails] == [
            ("b@example.de", "Zweite GmbH", "Hamburg", "550 unknown")
        ]
        forms = db.stats.get_failed_forms_today(PROFILE_A)
        assert [(row["company_name"], row["website"], row["error_message"])
                for row in forms] == [("Zweite GmbH", "https://zwei.example.de", "timeout")]

    def test_missing_profile_table_raises_and_rolls_back(self, db) -> None:
        with pytest.raises(Exception, match="does not exist"):
            db.stats.count_emails_sent_today(UNKNOWN)
        assert db.stats.count_forms_sent(PROFILE_B) == 0  # the connection is usable


class TestCrossProfile:
    def test_union_fallback_matches_the_sent_log_scan(self, db) -> None:
        fast = db.stats.get_cross_profile_dashboard_stats()
        assert fast == {"sent_today": 4, "total_sent": 3, "forms_sent": 1, "success_rate": 75.0}
        assert db.stats.count_emails_sent_today_all_profiles() == fast["sent_today"]
        assert db.stats.count_emails_sent_all_profiles() == fast["total_sent"]
        assert db.stats.count_forms_sent_all_profiles() == fast["forms_sent"]
        assert db.stats.get_email_outcomes_today_all_profiles() == {"success": 3, "total": 4}

    def test_without_profile_tables_everything_is_zero(self, pg_core_db) -> None:
        stats = pg_core_db.stats
        assert stats.count_emails_sent_today_all_profiles() == 0
        assert stats.count_emails_sent_all_profiles() == 0
        assert stats.count_forms_sent_all_profiles() == 0
        assert stats.get_email_outcomes_today_all_profiles() == {"success": 0, "total": 0}
