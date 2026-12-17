"""``SendingRepository`` (``db.sending``) on real PostgreSQL, no facade.

One test class per public method. The sent_log mirror of every write path is
covered end to end in test_sent_log.py; here each write also checks its own
mirror row so the repository stands on its own.
"""

from __future__ import annotations

from datetime import date, timedelta

import pytest

pytest.importorskip("psycopg2")

from database.profile_tables import suffix, table_name  # noqa: E402 - after the importorskip
from database.repositories.sending import KI_TEXT_WINDOW_DAYS  # noqa: E402 - after the importorskip
from test.repo_helpers import (  # noqa: E402
    PROFILE_A,
    PROFILE_B,
    add_company,
    query,
    sent_log_rows,
)

EMAILS_A = table_name("emails_sent", PROFILE_A)
KEY_A = suffix(PROFILE_A)


@pytest.fixture()
def db(pg_core_db):
    """A plain Database with profile A's tables and one company (id 1)."""
    pg_core_db.profile_tables.ensure_profile_tables(PROFILE_A)
    add_company(pg_core_db, email="info@example.de")
    return pg_core_db


def _send(db, status: str = "sent_1", **kwargs) -> int:
    """Record one first email of company 1 for profile A."""
    return db.sending.mark_email_sent(
        1, "info@example.de", "Muster GmbH", status,
        smtp_message_id="<m1@example.de>", profile_name=PROFILE_A, **kwargs,
    )


class TestMarkEmailSent:
    def test_inserts_and_mirrors(self, db) -> None:
        email_id = _send(db, pdf_count=1, provider_message_id="ses-1")
        rows = query(db, f"SELECT status, pdf_count, provider_message_id, "
                         f"first_sent_at IS NOT NULL FROM {EMAILS_A}")
        assert rows == [("sent_1", 1, "ses-1", True)]
        assert sent_log_rows(db) == {(KEY_A, "email", email_id, 1, "sent_1")}

    def test_new_attempt_replaces_the_failed_row(self, db) -> None:
        _send(db, status="failed")
        second = _send(db)
        assert query(db, f"SELECT id, status FROM {EMAILS_A}") == [(second, "sent_1")]
        assert sent_log_rows(db) == {(KEY_A, "email", second, 1, "sent_1")}

    def test_missing_table_raises(self, db) -> None:
        with pytest.raises(Exception, match="does not exist"):
            db.sending.mark_email_sent(1, "a@example.de", "X", "sent_1", profile_name=PROFILE_B)


class TestCountFailedCompanies:
    def test_counts_distinct_failed_companies(self, db) -> None:
        _send(db, status="failed")
        assert db.sending.count_failed_companies([1, 2], profile_name=PROFILE_A) == 1
        assert db.sending.count_failed_companies([], profile_name=PROFILE_A) == 0


class TestUpdateEmailStatus:
    def test_updates_row_and_mirror(self, db) -> None:
        email_id = _send(db)
        db.sending.update_email_status(email_id, "in_process", "x", profile_name=PROFILE_A)
        assert query(db, f"SELECT status, error_message FROM {EMAILS_A}") == [("in_process", "x")]
        assert sent_log_rows(db) == {(KEY_A, "email", email_id, 1, "in_process")}


class TestGetEmailStatus:
    def test_returns_status_or_none(self, db) -> None:
        email_id = _send(db)
        assert db.sending.get_email_status(email_id, profile_name=PROFILE_A) == "sent_1"
        assert db.sending.get_email_status(999, profile_name=PROFILE_A) is None


class TestMarkFollowupSent:
    def test_moves_the_given_row_to_sent_2(self, db) -> None:
        email_id = _send(db)
        result = db.sending.mark_followup_sent(
            1, "info@example.de", "Muster GmbH", "<f1@example.de>", "<m1@example.de>",
            "1. Januar", "2. Januar", profile_name=PROFILE_A, email_sent_id=email_id,
        )
        assert result == email_id
        rows = query(db, f"SELECT status, followup_message_id, smtp_message_id FROM {EMAILS_A}")
        assert rows == [("sent_2", "<f1@example.de>", "<m1@example.de>")]
        assert sent_log_rows(db) == {(KEY_A, "email", email_id, 1, "sent_2")}

    def test_keeps_the_note_of_an_unknown_outcome(self, db) -> None:
        email_id = _send(db)
        db.sending.mark_followup_sent(
            1, "info@example.de", "Muster GmbH", "<f1@example.de>", "<m1@example.de>",
            "", "", profile_name=PROFILE_A, email_sent_id=email_id, error_message="may have",
        )
        assert query(db, f"SELECT status, error_message FROM {EMAILS_A}") == [
            ("sent_2", "may have")]

    def test_company_without_record_gets_one(self, db) -> None:
        result = db.sending.mark_followup_sent(
            1, "info@example.de", "Muster GmbH", "<f1@example.de>", "<m1@example.de>",
            "", "", profile_name=PROFILE_A,
        )
        assert query(db, f"SELECT id, status FROM {EMAILS_A}") == [(result, "sent_2")]


DAY_1, DAY_2, DAY_3 = date(2026, 12, 9), date(2026, 12, 10), date(2026, 12, 14)


class TestKiTextFailures:
    """The days a firm got no AI letter text (revision 0003)."""

    def test_each_distinct_day_counts_once(self, db) -> None:
        record = db.sending.record_ki_text_failure
        assert record(PROFILE_A, 1, DAY_1, "WEBSITE_FETCH_FAILED (1001)") == 1
        assert record(PROFILE_A, 1, DAY_1, "TIMEOUT: again") == 1
        assert record(PROFILE_A, 1, DAY_2, "TIMEOUT") == 2
        assert record(PROFILE_A, 1, DAY_3, "TIMEOUT") == 3
        assert query(db, "SELECT day, reason FROM ki_text_failures ORDER BY day")[:1] == [
            (DAY_1, "WEBSITE_FETCH_FAILED (1001)")]

    def test_days_belong_to_one_profile_and_one_firm(self, db) -> None:
        add_company(db, name="Zweite GmbH")
        db.sending.record_ki_text_failure(PROFILE_A, 1, DAY_1, "x")
        assert db.sending.record_ki_text_failure(PROFILE_B, 1, DAY_2, "x") == 1
        assert db.sending.record_ki_text_failure(PROFILE_A, 2, DAY_2, "x") == 1

    def test_a_long_reason_is_cut(self, db) -> None:
        db.sending.record_ki_text_failure(PROFILE_A, 1, DAY_1, "x" * 900)
        assert query(db, "SELECT LENGTH(reason) FROM ki_text_failures") == [(500,)]

    def test_a_sent_mail_clears_the_days_of_that_profile_only(self, db) -> None:
        db.sending.record_ki_text_failure(PROFILE_A, 1, DAY_1, "x")
        db.sending.record_ki_text_failure(PROFILE_A, 1, DAY_2, "x")
        db.sending.record_ki_text_failure(PROFILE_B, 1, DAY_1, "x")
        db.sending.clear_ki_text_failures(PROFILE_A, 1)
        assert query(db, "SELECT profile_id FROM ki_text_failures") == [(PROFILE_B,)]
        assert db.sending.record_ki_text_failure(PROFILE_A, 1, DAY_3, "x") == 1

    def test_only_the_days_of_the_last_30_count(self, db) -> None:
        """Days 1, 2 and 40: on day 40 the first two are out of the window."""
        record = db.sending.record_ki_text_failure
        day_1 = date(2026, 12, 1)
        record(PROFILE_A, 1, day_1, "x")
        record(PROFILE_A, 1, day_1 + timedelta(days=1), "x")
        assert record(PROFILE_A, 1, day_1 + timedelta(days=39), "x") == 1

    def test_the_window_holds_today_and_the_29_days_before(self, db) -> None:
        assert KI_TEXT_WINDOW_DAYS == 30
        record = db.sending.record_ki_text_failure
        today = date(2026, 12, 31)
        record(PROFILE_A, 1, today - timedelta(days=30), "out")
        record(PROFILE_A, 1, today - timedelta(days=29), "in")
        assert record(PROFILE_A, 1, today, "x") == 2

    def test_an_unknown_firm_raises_and_records_nothing(self, db) -> None:
        with pytest.raises(Exception, match="foreign key"):
            db.sending.record_ki_text_failure(PROFILE_A, 99, DAY_1, "x")
        assert db.sending.record_ki_text_failure(PROFILE_A, 1, DAY_1, "x") == 1


class TestStatisticsAndTracking:
    def test_sent_statistics_count_today(self, db) -> None:
        _send(db)
        stats = db.sending.get_sent_statistics(profile_name=PROFILE_A)
        assert (stats["total"], stats["success"], stats["failed"]) == (1, 1, 0)

    def test_sent_statistics_missing_table_is_zero(self, db) -> None:
        assert db.sending.get_sent_statistics(profile_name=PROFILE_B)["total"] == 0

    def test_sent_emails_for_tracking_tab(self, db) -> None:
        email_id = _send(db)
        rows = db.sending.get_sent_emails(limit=10, profile_name=PROFILE_A)
        assert [(r["id"], r["email_address"], r["company_name"]) for r in rows] == [
            (email_id, "info@example.de", "Muster GmbH")
        ]


class TestPendingEmails:
    def test_pending_rows_of_one_profile(self, db) -> None:
        _send(db)
        _send(db, status="failed")  # a failed row is not pending
        rows = db.sending.get_pending_emails(profile_name=PROFILE_A)
        assert [r["status"] for r in rows] == ["sent_1"]
        assert rows[0]["first_sent_at"] is not None

    def test_pending_rows_across_profiles_are_tagged(self, db) -> None:
        _send(db)
        rows = db.sending.get_pending_emails_all_profiles([PROFILE_A, PROFILE_B])
        assert [(r["profile_name"], r["status"]) for r in rows] == [(PROFILE_A, "sent_1")]
        assert db.sending.get_pending_emails_all_profiles([]) == []


class TestRecipientRelease:
    def test_count_then_delete_with_sent_log(self, db) -> None:
        _send(db)
        query(db, "INSERT INTO emails_sent (company_id, recipient_email, status) "
                  "VALUES (1, ' INFO@example.de', 'sent_1')")
        assert db.sending.count_sends_to_recipient("info@EXAMPLE.de ") == {
            KEY_A: 1, "__base__": 1,
        }
        assert db.sending.delete_sends_to_recipient("info@example.de") == {
            KEY_A: 1, "__base__": 1,
        }
        assert query(db, f"SELECT COUNT(*) FROM {EMAILS_A}") == [(0,)]
        assert sent_log_rows(db) == set()

    @pytest.mark.parametrize("bad", ["", "   ", "no-at-sign"])
    def test_invalid_address_rejected(self, db, bad: str) -> None:
        with pytest.raises(ValueError):
            db.sending.count_sends_to_recipient(bad)
        with pytest.raises(ValueError):
            db.sending.delete_sends_to_recipient(bad)
