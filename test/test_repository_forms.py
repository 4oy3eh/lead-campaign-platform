"""``FormsRepository`` (``db.forms``) on real PostgreSQL, no facade.

Fixture: profile A's tables and three companies - 1 and 2 share a website,
3 has its own; all have a CEO, as the sender modes require.
"""

from __future__ import annotations

import pytest

pytest.importorskip("psycopg2")

from database.filter_params import CampaignFilterParams  # noqa: E402 - after the importorskip
from database.profile_tables import suffix, table_name  # noqa: E402
from shared.delivery_outcome import DeliveryUnknownError  # noqa: E402
from test.repo_helpers import (  # noqa: E402
    PROFILE_A,
    PROFILE_B,
    add_company,
    query,
    sent_log_rows,
)

EMAILS_A = table_name("emails_sent", PROFILE_A)
FORMS_A = table_name("contact_forms_sent", PROFILE_A)
SHARED = "https://muster.example.de"
READY = {
    "website": SHARED, "status": "ready", "contact_page_url": f"{SHARED}/kontakt",
    "form_action": "/send", "form_method": "post", "form_fields": {"name": "text"},
}


@pytest.fixture()
def db(pg_core_db):
    """A plain Database with profile A's tables and companies 1-3."""
    pg_core_db.profile_tables.ensure_profile_tables(PROFILE_A)
    ceo = {"ceo_name": "Erika Muster", "ceo_gender": "Frau", "country": "DE"}
    add_company(pg_core_db, "Muster GmbH", website=SHARED, **ceo)
    add_company(pg_core_db, "Muster Filiale", website=SHARED, **ceo)
    add_company(pg_core_db, "Beispiel AG", website="https://beispiel.example.de", **ceo)
    return pg_core_db


def _ids(rows: list[dict], key: str = "company_id") -> list[int]:
    return [row[key] for row in rows]


def _mail(db, company_id: int, status: str, to: str = "info@example.de", **fields: str) -> int:
    return db.sending.mark_email_sent(company_id, to, "Muster", status,
                                      profile_name=PROFILE_A, **fields)


def _fast(db, test_address: str = "tester@example.com") -> list[tuple]:
    """(company, KI text) of the fast list, with *test_address* set in the app."""
    rows = db.forms.get_companies_for_forms_fast(profile_name=PROFILE_A, test_address=test_address)
    return [(row["company_id"], row["ki_url_text"]) for row in rows]


def _test_campaign(db, test_email: str) -> None:
    """A test campaign that sent to *test_email*."""
    db.scheduled.create_scheduled_campaign(
        PROFILE_A, "Firma", "Test", "2026-12-04", "08:00", "18:00",
        campaign_settings_json=f'{{"test_email": "{test_email}"}}', is_test=True)


def _offered(db) -> dict[str, list[int]]:
    """The firms each sender mode offers."""
    params = CampaignFilterParams(profile_name=PROFILE_A, filter_countries=["DE"])
    return {
        "fast": _ids(db.forms.get_companies_for_forms_fast(profile_name=PROFILE_A)),
        "sender": _ids(db.forms.get_companies_for_forms_sender(10, profile_name=PROFILE_A)),
        "start": _ids(db.forms.get_companies_for_forms_start(params)),
    }


class TestUpserts:
    def test_upsert_contact_form_inserts_then_updates(self, db) -> None:
        db.forms.upsert_contact_form(1, READY)
        db.forms.upsert_contact_form(1, {**READY, "status": "captcha", "has_captcha": True})
        rows = query(db, "SELECT company_id, status, has_captcha, form_fields FROM contact_forms")
        assert rows == [(1, "captcha", True, {"name": "text"})]

    def test_upsert_for_website_writes_every_company_of_it(self, db) -> None:
        count = db.forms.upsert_contact_form_for_website(
            SHARED, {**READY, "form_method": "x" * 30, "status": "y" * 30}
        )
        assert count == 2
        rows = query(db, "SELECT company_id, form_method, status FROM contact_forms "
                         "ORDER BY company_id")
        assert rows == [(1, "x" * 10, "y" * 20), (2, "x" * 10, "y" * 20)]


class TestMarkFormResult:
    def test_sent_and_failed_are_recorded_and_mirrored(self, db) -> None:
        db.forms.mark_form_result_atomic(1, "sent", profile_name=PROFILE_A)
        db.forms.mark_form_result_atomic(3, "failed", "timeout", profile_name=PROFILE_A)
        rows = query(db, f"SELECT company_id, status, error_message FROM {FORMS_A} ORDER BY id")
        assert rows == [(1, "sent", None), (3, "failed", "timeout")]
        key = suffix(PROFILE_A)
        assert sent_log_rows(db) == {(key, "form", 1, 1, "sent"), (key, "form", 2, 3, "failed")}

    def test_skip_status_writes_nothing(self, db) -> None:
        db.forms.mark_form_result_atomic(1, "skipped_captcha", skip_reason="captcha",
                                         profile_name=PROFILE_A)
        assert query(db, f"SELECT COUNT(*) FROM {FORMS_A}") == [(0,)]


class TestTabReads:
    def test_contact_forms_stats(self, db) -> None:
        db.forms.upsert_contact_form_for_website(SHARED, READY)
        db.forms.upsert_contact_form(3, {"website": "x", "status": "none"})
        db.forms.mark_form_result_atomic(1, "sent", profile_name=PROFILE_A)
        stats = db.forms.get_contact_forms_stats(profile_name=PROFILE_A)
        assert (stats["total"], stats["ready"], stats["no_form"], stats["sent"]) == (3, 2, 1, 1)

    def test_sent_forms_join_the_company(self, db) -> None:
        db.forms.mark_form_result_atomic(3, "sent", profile_name=PROFILE_A)
        rows = db.forms.get_sent_forms(profile_name=PROFILE_A)
        assert [(r["company_id"], r["company_name"], r["status"]) for r in rows] == [
            (3, "Beispiel AG", "sent")
        ]


class TestSenderSelections:
    def test_preparer_returns_one_row_per_unanalysed_website(self, db) -> None:
        rows = db.forms.get_companies_for_forms_preparer(limit=10)
        assert sorted(_ids(rows, "id")) == [1, 3]
        db.forms.upsert_contact_form_for_website(SHARED, READY)
        assert _ids(db.forms.get_companies_for_forms_preparer(limit=10), "id") == [3]
        overwrite = db.forms.get_companies_for_forms_preparer(limit=10, overwrite=True)
        assert len(overwrite) == 2

    def test_sender_skips_companies_already_sent(self, db) -> None:
        db.forms.upsert_contact_form_for_website(SHARED, READY)
        db.forms.mark_form_result_atomic(1, "sent", profile_name=PROFILE_A)
        rows = db.forms.get_companies_for_forms_sender(limit=10, profile_name=PROFILE_A)
        assert _ids(rows) == [2]
        assert rows[0]["form_fields"] == {"name": "text"}

    def test_a_form_that_may_have_arrived_counts_as_sent(self, db) -> None:
        """A refused one is offered again."""
        db.forms.upsert_contact_form_for_website(SHARED, READY)
        for company_id, error in ((1, str(DeliveryUnknownError("closed"))), (2, "refused")):
            db.forms.mark_form_result_atomic(company_id, "failed", error, profile_name=PROFILE_A)
        params = CampaignFilterParams(profile_name=PROFILE_A, filter_countries=["DE"])
        assert _ids(db.forms.get_companies_for_forms_sender(10, profile_name=PROFILE_A)) == [2]
        assert _ids(db.forms.get_companies_for_forms_start(params)) == [2, 3]
        for company_id in (1, 2):
            db.sending.mark_email_sent(company_id, "info@example.de", "Muster", "sent_1",
                                       profile_name=PROFILE_A)
        assert _ids(db.forms.get_companies_for_forms_fast(profile_name=PROFILE_A)) == [2]

    def test_start_mode_puts_ready_forms_first(self, db) -> None:
        db.forms.upsert_contact_form(3, {**READY, "website": "https://beispiel.example.de"})
        params = CampaignFilterParams(profile_name=PROFILE_A, filter_countries=["DE"])
        rows = db.forms.get_companies_for_forms_start(params, limit=10)
        assert _ids(rows) == [3, 1, 2]
        assert rows[0]["form_status"] == "ready"

    def test_fast_mode_needs_a_sent_email_and_a_ready_form(self, db) -> None:
        db.forms.upsert_contact_form_for_website(SHARED, READY)
        db.sending.mark_email_sent(2, "info@example.de", "Muster Filiale", "sent_1",
                                   ki_text="Hallo", profile_name=PROFILE_A)
        rows = db.forms.get_companies_for_forms_fast(profile_name=PROFILE_A)
        assert [(r["company_id"], r["ki_url_text"]) for r in rows] == [(2, "Hallo")]

    def test_fast_mode_offers_a_firm_once_with_its_newest_mail(self, db) -> None:
        db.forms.upsert_contact_form_for_website(SHARED, READY)
        for text in ("first", "second"):
            _mail(db, 1, "sent_1", ki_text=text)
        rows = db.forms.get_companies_for_forms_fast(profile_name=PROFILE_A)
        assert [(r["company_id"], r["ki_url_text"]) for r in rows] == [(1, "second")]

    def test_the_newest_mail_that_arrived_counts(self, db) -> None:
        """A failed mail after it changes nothing; a firm whose only mail failed is left out."""
        db.forms.upsert_contact_form_for_website(SHARED, READY)
        db.forms.upsert_contact_form(3, {**READY, "website": "https://beispiel.example.de"})
        _mail(db, 1, "sent_1", ki_text="angekommen")
        _mail(db, 1, "failed")
        _mail(db, 2, "sent_1", ki_text="zweite")
        query(db, f"INSERT INTO {EMAILS_A} (company_id, status, sent_at) "
                  "VALUES (2, 'failed', NOW() - INTERVAL '1 year')")
        _mail(db, 3, "failed")
        rows = db.forms.get_companies_for_forms_fast(profile_name=PROFILE_A)
        assert [(r["company_id"], r["ki_url_text"]) for r in rows] == [
            (2, "zweite"), (1, "angekommen")]
        assert _offered(db) == {"fast": [2, 1], "sender": [1, 2], "start": []}

    @pytest.mark.parametrize("status", ["blocked", "in_process", "replied"])
    def test_no_mode_offers_a_firm_that_is_blocked_or_replied(self, db, status) -> None:
        """A later mail to it changes nothing."""
        db.forms.upsert_contact_form_for_website(SHARED, READY)
        _mail(db, 1, status)
        _mail(db, 1, "sent_1")
        _mail(db, 2, "sent_2")
        assert _offered(db) == {"fast": [2], "sender": [2], "start": [3]}

    def test_no_mode_offers_a_firm_whose_mail_bounced(self, db) -> None:
        """The reply check turns the row of the bounced mail into a failed one."""
        db.forms.upsert_contact_form_for_website(SHARED, READY)
        bounced = _mail(db, 1, "sent_1", smtp_message_id="<1@example.de>")
        _mail(db, 1, "sent_1")
        db.sending.update_email_status(bounced, "failed", "Hard bounce", profile_name=PROFILE_A)
        assert _offered(db) == {"fast": [], "sender": [2], "start": [2, 3]}

    def test_no_mode_offers_a_firm_blocked_after_its_mail(self, db) -> None:
        """Its mail stays "sent": only the campaign it was blocked in knows. Per profile."""
        db.forms.upsert_contact_form_for_website(SHARED, READY)
        for company_id, profile in ((1, PROFILE_A), (2, PROFILE_B)):
            _mail(db, company_id, "sent_1")
            campaign_id = db.scheduled.create_scheduled_campaign(
                profile, "Firma", "Test", "2026-12-04", "08:00", "18:00")
            db.scheduled.add_companies_to_scheduled_campaign(campaign_id, [company_id])
            db.scheduled.block_scheduled_company(campaign_id, company_id)
        assert _offered(db) == {"fast": [2], "sender": [2], "start": [3]}

    def test_every_mode_names_where_the_homepage_redirects(self, db) -> None:
        """The form engine counts that site as the firm's own (``same_site``)."""
        db.forms.upsert_contact_form_for_website(SHARED, READY)
        db.enrichment.save_company_final_url(SHARED, "https://neu.example.de/")
        _mail(db, 1, "sent_1")
        params = CampaignFilterParams(profile_name=PROFILE_A, filter_countries=["DE"])
        for rows in (db.forms.get_companies_for_forms_fast(profile_name=PROFILE_A),
                     db.forms.get_companies_for_forms_sender(10, profile_name=PROFILE_A),
                     db.forms.get_companies_for_forms_start(params)):
            assert {row["final_url"] for row in rows if row["website"] == SHARED} == {
                "https://neu.example.de/"}


class TestTestAddresses:
    """A mail to a test address never reached the firm: the fast list ignores it."""

    def test_a_firm_whose_only_mail_went_to_the_test_address_is_left_out(self, db) -> None:
        db.forms.upsert_contact_form_for_website(SHARED, READY)
        _mail(db, 1, "sent_1", to="Tester@Example.com")
        _mail(db, 2, "sent_1", ki_text="echt")
        assert _fast(db) == [(2, "echt")]

    def test_a_real_mail_besides_a_test_mail_still_counts(self, db) -> None:
        """Its text and dates come from the real one, even when the test mail is newer."""
        db.forms.upsert_contact_form_for_website(SHARED, READY)
        _mail(db, 1, "sent_1", ki_text="an die Firma", to="info@muster.example.de")
        _mail(db, 1, "sent_1", ki_text="Test", to="tester@example.com")
        assert _fast(db) == [(1, "an die Firma")]

    def test_a_test_address_changed_after_the_mail_is_still_one(self, db) -> None:
        """The old one is known from the test campaign that sent to it."""
        db.forms.upsert_contact_form_for_website(SHARED, READY)
        _test_campaign(db, "alt@example.com")
        _mail(db, 1, "sent_1", to="ALT@example.com")
        _mail(db, 2, "sent_1", ki_text="echt")
        assert _fast(db, test_address="neu@example.com") == [(2, "echt")]

    def test_no_test_address_set_leaves_every_mail_counted(self, db) -> None:
        db.forms.upsert_contact_form_for_website(SHARED, READY)
        _mail(db, 1, "sent_1", ki_text="echt")
        query(db, f"UPDATE {EMAILS_A} SET recipient_email = NULL")
        assert _fast(db, test_address=" ") == [(1, "echt")]

