"""A firm mailed in two campaigns gets one followup (``latest_mail_condition``).

It has two rows at ``sent_1``: nothing prevents the second one. The followup
goes to the newer mail and closes both; a first mail sent after it is due a
followup of its own.
"""

from __future__ import annotations

from typing import Any

import pytest

pytest.importorskip("psycopg2")

from database.profile_tables import table_name  # noqa: E402 - after the importorskip
from test.repo_helpers import PROFILE_A, add_company, query  # noqa: E402

EMAILS = table_name("emails_sent", PROFILE_A)


@pytest.fixture()
def db(pg_core_db: Any) -> Any:
    """Firm 1 with two open mails: row 1 is 30 days old, row 2 is 8."""
    pg_core_db.profile_tables.ensure_profile_tables(PROFILE_A)
    add_company(pg_core_db, email="info@example.de")
    _mail(pg_core_db, 30)
    _mail(pg_core_db, 8)
    return pg_core_db


def _mail(db: Any, days_ago: int, address: str = "info@example.de",
          status: str = "sent_1") -> int:
    """One mail to firm 1, its id."""
    email_id = db.sending.mark_email_sent(1, address, "Firma", status, smtp_message_id="<m@x>",
                                          profile_name=PROFILE_A)
    query(db, f"UPDATE {EMAILS} SET sent_at = NOW() - %s * INTERVAL '1 day' WHERE id = %s",
          (days_ago, email_id))
    return email_id


def _followup(db: Any, email_sent_id: int) -> None:
    db.sending.mark_followup_sent(1, "info@example.de", "Firma", "<f@x>", "<m@x>", "", "",
                                  profile_name=PROFILE_A, email_sent_id=email_sent_id)


def _due(db: Any) -> list[int]:
    """The rows due a followup; the three ways to ask must agree."""
    due = [r["email_sent_id"] for r in db.followups.get_companies_for_followup(
        0, profile_name=PROFILE_A)]
    every_id = [row[0] for row in query(db, f"SELECT id FROM {EMAILS} ORDER BY id")]
    assert due == [r["email_sent_id"] for r in db.followups.get_companies_for_followup_by_ids(
        every_id, profile_name=PROFILE_A)]
    assert set(due) == {i for i in every_id
                        if db.sending.get_email_status(i, profile_name=PROFILE_A) == "sent_1"}
    return due


def test_the_newest_mail_is_answered(db: Any) -> None:
    assert _due(db) == [2]


@pytest.mark.parametrize("answered", [1, 2])
def test_one_followup_closes_both_rows_for_the_next_run(db: Any, answered: int) -> None:
    """Also when it answered the older one, from a list loaded earlier."""
    _followup(db, answered)
    assert _due(db) == []
    open_rows = query(db, f"SELECT id FROM {EMAILS} WHERE status = 'sent_1'")
    assert open_rows == [(3 - answered,)], "replies and statistics still see the other mail"


def test_a_first_mail_after_the_followup_gets_its_own(db: Any) -> None:
    _followup(db, 2)
    query(db, f"UPDATE {EMAILS} SET sent_at = NOW() - INTERVAL '5 days' WHERE id = 2")
    assert _due(db) == []
    assert _mail(db, 1) == 3
    assert _due(db) == [3]


def test_an_answered_later_mail_ends_the_older_one_too(db: Any) -> None:
    db.sending.update_email_status(2, "in_process", profile_name=PROFILE_A)
    assert _due(db) == []


def test_a_failed_or_a_test_mail_does_not_hide_the_real_one(db: Any) -> None:
    _mail(db, 1, address="test@sender.example")
    _mail(db, 1, status="failed")
    assert _due(db) == [2, 3]


def test_a_later_mail_no_followup_can_answer_does_not_hide_the_older_one(db: Any) -> None:
    query(db, f"UPDATE {EMAILS} SET smtp_message_id = NULL WHERE id = 2")
    due = db.followups.get_companies_for_followup(0, profile_name=PROFILE_A)
    assert [row["email_sent_id"] for row in due] == [1]
    assert db.sending.get_email_status(1, profile_name=PROFILE_A) == "sent_1"


def test_a_test_mail_with_a_followup_does_not_hide_the_real_one(db: Any) -> None:
    db.scheduled.create_scheduled_campaign(
        PROFILE_A, "Firma", "Test", "2026-12-04", "00:00", "23:59", is_test=True,
        campaign_settings_json='{"test_mode": true, "test_email": "Test@sender.example"}')
    _followup(db, _mail(db, 1, address="test@sender.example"))
    assert _due(db) == [2]


def test_a_firm_with_a_new_address_gets_one(db: Any) -> None:
    query(db, "UPDATE companies SET email = 'Neu@example.de' WHERE id = 1")
    assert _mail(db, 1, address="neu@example.de") == 3
    assert _due(db) == [3]


def test_mails_without_a_date_collapse_too(db: Any) -> None:
    query(db, f"UPDATE {EMAILS} SET sent_at = NULL")
    ids = db.followups.get_companies_for_followup_by_ids([1, 2], profile_name=PROFILE_A)
    assert [row["email_sent_id"] for row in ids] == [2]
