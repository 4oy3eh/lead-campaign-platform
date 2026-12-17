"""``FollowupsRepository`` (``db.followups``) on real PostgreSQL, no facade."""

from __future__ import annotations

from datetime import date, timedelta

import pytest

pytest.importorskip("psycopg2")

from database.profile_tables import table_name  # noqa: E402 - after the importorskip
from test.repo_helpers import PROFILE_A, PROFILE_B, add_company, query  # noqa: E402

EMAILS_A = table_name("emails_sent", PROFILE_A)


@pytest.fixture()
def db(pg_core_db):
    """A plain Database with company 1 (a CEO) mailed 10 days ago and company 2 today."""
    pg_core_db.profile_tables.ensure_profile_tables(PROFILE_A)
    add_company(pg_core_db, "Muster GmbH", ceo_name="Erika Maria Muster", ceo_gender="Frau")
    add_company(pg_core_db, "Beispiel AG")
    for company in (1, 2):
        pg_core_db.sending.mark_email_sent(
            company, f"info{company}@example.de", "Firma", "sent_1",
            smtp_message_id=f"<{company}@example.de>", pdf_count=1, profile_name=PROFILE_A,
        )
    query(pg_core_db, f"UPDATE {EMAILS_A} SET sent_at = NOW() - INTERVAL '10 days' "
                      "WHERE company_id = 1")
    return pg_core_db


def _followup(db, scheduled_date: str, time_start: str | None = None) -> int:
    return db.followups.create_scheduled_followup(
        None, PROFILE_A, "Firma A", scheduled_date, email_sent_ids="[1]",
        time_start=time_start, delay_seconds=30,
    )


class TestCandidates:
    def test_due_after_the_given_days_with_normalised_fields(self, db) -> None:
        rows = db.followups.get_companies_for_followup(7, profile_name=PROFILE_A)
        assert [r["company_id"] for r in rows] == [1]
        row = rows[0]
        assert (row["vorname"], row["nachname"], row["anrede"]) == ("Erika Maria", "Muster", "Frau")
        assert (row["email_sent_id"], row["pdf_count"]) == (1, 1)

    def test_creates_missing_profile_tables_first(self, db) -> None:
        assert db.followups.get_companies_for_followup(0, profile_name=PROFILE_B) == []
        assert table_name("emails_sent", PROFILE_B) in (
            db.profile_tables.get_all_profile_table_names("emails_sent")
        )

    def test_by_ids_only_rows_still_at_sent_1(self, db) -> None:
        db.sending.update_email_status(2, "in_process", profile_name=PROFILE_A)
        rows = db.followups.get_companies_for_followup_by_ids([1, 2], profile_name=PROFILE_A)
        assert [r["email_sent_id"] for r in rows] == [1]
        assert db.followups.get_companies_for_followup_by_ids([], profile_name=PROFILE_A) == []


class TestScheduledFollowups:
    def test_create_read_update_delete(self, db) -> None:
        followup_id = _followup(db, "2026-12-10", "09:00")
        row = db.followups.get_scheduled_followup(followup_id)
        assert (row["status"], row["delay_seconds"], row["email_sent_ids"]) == ("pending", 30, "[1]")
        db.followups.update_scheduled_followup(followup_id, status="failed",
                                               last_error="smtp", not_a_column=1)
        assert db.followups.get_scheduled_followup(followup_id)["last_error"] == "smtp"
        db.followups.delete_scheduled_followup(followup_id)
        assert db.followups.get_scheduled_followup(followup_id) is None

    def test_list_is_ordered_and_filtered(self, db) -> None:
        late, early = _followup(db, "2026-12-20"), _followup(db, "2026-12-01")
        db.followups.update_scheduled_followup(late, status="sent")
        assert [f["id"] for f in db.followups.get_scheduled_followups()] == [early, late]
        assert [f["id"] for f in db.followups.get_scheduled_followups(["sent"])] == [late]

    def test_cancel_pending_leaves_other_statuses(self, db) -> None:
        pending, sent = _followup(db, "2026-12-01"), _followup(db, "2026-12-02")
        db.followups.update_scheduled_followup(sent, status="sent")
        assert db.followups.cancel_pending_scheduled_followups() == [pending]
        assert db.followups.get_scheduled_followup(sent)["status"] == "sent"

    def test_due_uses_the_local_date(self, db) -> None:
        today = date.today()
        due = _followup(db, (today - timedelta(days=1)).isoformat())
        _followup(db, (today + timedelta(days=1)).isoformat())
        assert [f["id"] for f in db.followups.get_pending_followups_due()] == [due]
