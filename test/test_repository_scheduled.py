"""``ScheduledRepository`` (``db.scheduled``) on real PostgreSQL, no facade."""

from __future__ import annotations

import pytest

pytest.importorskip("psycopg2")

from database.profile_tables import suffix, table_name  # noqa: E402 - after the importorskip
from test.repo_helpers import (  # noqa: E402
    PROFILE_A,
    add_company,
    query,
    sent_log_rows,
)

EMAILS_A = table_name("emails_sent", PROFILE_A)
FORMS_A = table_name("contact_forms_sent", PROFILE_A)


@pytest.fixture()
def db(pg_core_db):
    """A plain Database with profile A's tables and companies 1-3."""
    pg_core_db.profile_tables.ensure_profile_tables(PROFILE_A)
    for name in ("Muster GmbH", "Beispiel AG", "Probe KG"):
        add_company(pg_core_db, name, email=f"info@{name.split()[0].lower()}.example.de")
    return pg_core_db


def _campaign(db, companies=(1, 2), date: str = "2026-12-10") -> int:
    """Create a campaign of profile A with the given companies reserved."""
    campaign_id = db.scheduled.create_scheduled_campaign(
        PROFILE_A, "Firma A", "Dezember", date, "08:00", "16:00", is_test=True,
    )
    db.scheduled.add_companies_to_scheduled_campaign(campaign_id, list(companies))
    return campaign_id


def _statuses(db, campaign_id: int) -> dict[int, str]:
    rows = db.scheduled.get_scheduled_campaign_companies(campaign_id)
    return {row["company_id"]: row["status"] for row in rows}


class TestCampaigns:
    def test_create_and_read_back(self, db) -> None:
        campaign_id = _campaign(db)
        campaign = db.scheduled.get_scheduled_campaign(campaign_id)
        assert (campaign["name"], campaign["is_test"], campaign["company_count"]) == (
            "Dezember", 1, 2,
        )
        assert db.scheduled.get_scheduled_campaign(999) is None

    def test_list_is_ordered_and_filtered(self, db) -> None:
        late, early = _campaign(db, (1,), "2026-12-20"), _campaign(db, (2,), "2026-12-01")
        db.scheduled.update_scheduled_campaign(late, status="running", no_such_column=1)
        assert [c["id"] for c in db.scheduled.get_scheduled_campaigns()] == [early, late]
        running = db.scheduled.get_scheduled_campaigns(["running"])
        assert [c["id"] for c in running] == [late]

    def test_delete_cascades_to_companies(self, db) -> None:
        campaign_id = _campaign(db)
        db.scheduled.delete_scheduled_campaign(campaign_id)
        assert db.scheduled.get_scheduled_campaigns() == []
        assert query(db, "SELECT COUNT(*) FROM scheduled_campaign_companies") == [(0,)]


class TestReservedCompanies:
    def test_replace_and_reserved_ids(self, db) -> None:
        campaign_id = _campaign(db)
        db.scheduled.replace_reserved_companies(campaign_id, [2, 3])
        assert _statuses(db, campaign_id) == {2: "reserved", 3: "reserved"}
        assert db.scheduled.get_reserved_company_ids() == {2, 3}

    def test_company_status_updates_counts(self, db) -> None:
        campaign_id = _campaign(db, (1, 2, 3))
        db.scheduled.update_scheduled_company_status(campaign_id, 1, "sent",
                                                     sent_at="2026-12-10T09:00:00+00:00")
        db.scheduled.update_scheduled_company_status(campaign_id, 2, "failed", "550")
        db.scheduled.release_scheduled_company(campaign_id, 3)
        campaign = db.scheduled.get_scheduled_campaign(campaign_id)
        assert (campaign["sent_count"], campaign["failed_count"]) == (1, 1)
        assert db.scheduled.get_reserved_company_ids() == set()
        sent = db.scheduled.get_scheduled_campaign_companies(campaign_id, "sent")
        assert [(r["company_id"], r["company_name"]) for r in sent] == [(1, "Muster GmbH")]

    def test_already_mailed_since_the_first_campaign_of_the_chain(self, db) -> None:
        """Mails to a test address of a test campaign do not count."""
        first = db.scheduled.create_scheduled_campaign(
            PROFILE_A, "Firma A", "Dezember", "2026-12-10", "08:00", "16:00",
            campaign_settings_json='{"test_email": "test@sender.example"}', is_test=True)
        db.scheduled.add_companies_to_scheduled_campaign(first, [1, 2, 3])
        db.sending.mark_email_sent(1, "test@sender.example", "A", "sent_1", profile_name=PROFILE_A)
        db.sending.mark_email_sent(2, "info@beispiel.example.de", "B", "sent_1",
                                   profile_name=PROFILE_A)
        again = _campaign(db, (1, 2, 3))  # Reschedule: planned after these mails
        query(db, "UPDATE scheduled_campaigns SET parent_id = %s, "
                  "created_at = NOW() + INTERVAL '1 hour' WHERE id = %s", (first, again))
        mailed = db.scheduled.get_reserved_already_mailed(again)
        assert [(row["company_id"], row["status"]) for row in mailed] == [(2, "sent_1")]
        query(db, "UPDATE scheduled_campaigns SET parent_id = NULL WHERE id = %s", (again,))
        assert db.scheduled.get_reserved_already_mailed(again) == []

    def test_already_mailed_names_the_delivered_mail_first(self, db) -> None:
        """A later attempt that may have arrived does not hide one that went out."""
        campaign_id = _campaign(db, (1,))
        db.sending.mark_email_sent(1, "info@muster.example.de", "A", "sent_1",
                                   profile_name=PROFILE_A)
        db.sending.mark_email_sent(1, "info@muster.example.de", "A", "failed",
                                   error_message="[may have arrived] read timeout",
                                   profile_name=PROFILE_A)
        mailed = db.scheduled.get_reserved_already_mailed(campaign_id)
        assert [(row["company_id"], row["status"]) for row in mailed] == [(1, "sent_1")]

    def test_detail_lists_company_fields(self, db) -> None:
        detail = db.scheduled.get_scheduled_campaign_companies_detail(_campaign(db))
        assert [row["name"] for row in detail] == ["Beispiel AG", "Muster GmbH"]


class TestUndoAndBlock:
    def test_release_test_campaign_deletes_its_sends(self, db) -> None:
        campaign_id = _campaign(db)
        db.sending.mark_email_sent(1, "a@example.de", "A", "sent_1", profile_name=PROFILE_A)
        db.sending.mark_email_sent(3, "c@example.de", "C", "sent_1", profile_name=PROFILE_A)
        db.forms.mark_form_result_atomic(2, "sent", profile_name=PROFILE_A)
        assert db.scheduled.release_test_campaign(campaign_id) == 1
        assert query(db, f"SELECT company_id FROM {EMAILS_A}") == [(3,)]
        assert query(db, f"SELECT COUNT(*) FROM {FORMS_A}") == [(0,)]
        assert {row[3] for row in sent_log_rows(db)} == {3}
        assert set(_statuses(db, campaign_id).values()) == {"released"}
        assert db.scheduled.release_test_campaign(999) == 0

    def test_block_hardens_a_failed_row(self, db) -> None:
        campaign_id = _campaign(db)
        db.sending.mark_email_sent(1, "a@example.de", "A", "failed", profile_name=PROFILE_A)
        db.scheduled.block_scheduled_company(campaign_id, 1)
        assert query(db, f"SELECT status FROM {EMAILS_A}") == [("blocked",)]
        assert {row[4] for row in sent_log_rows(db)} == {"blocked"}
        assert _statuses(db, campaign_id)[1] == "blocked_by_user"

    def test_block_never_mailed_company_writes_a_blocked_row(self, db) -> None:
        campaign_id = _campaign(db)
        db.scheduled.block_scheduled_company(campaign_id, 2)
        assert query(db, f"SELECT company_id, status, error_message FROM {EMAILS_A}") == [
            (2, "blocked", "blocked_by_user")
        ]
        assert sent_log_rows(db) == {(suffix(PROFILE_A), "email", 1, 2, "blocked")}
