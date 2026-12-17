"""Integration tests for the sent_log fast index (PostgreSQL only).

Creates a throwaway database per test on the PostgreSQL test server (the
``pg_database`` fixture in conftest.py), builds a minimal fixture schema
(companies + base and per-profile sent tables), and verifies the points below.

1. ensure_sent_log() — backfill correctness, idempotency, healing of
   rows written/updated by app versions that do not mirror into sent_log.
2. Every mirrored write/update/delete path
   (mark_email_sent, mark_followup_sent, update_email_status, form writes,
   delete_sends_to_recipient, release_test_campaign, block_scheduled_company).
3. Read parity: load_sent_history / load_sent_history_all_profiles return
   identical results through the sent_log fast path and the legacy UNION
   fallback (forced via ``db.sent_log._ok = False``).
4. first_sent_at — the day email_1 went out, which the reply check's search
   window depends on: added and backfilled on an old table, preserved when
   mark_followup_sent moves sent_at to the followup's time.

Skipped entirely when the PostgreSQL server is unreachable.
"""
from __future__ import annotations

import pytest

pytest.importorskip("psycopg2")

from database.connection import Database  # noqa: E402
from database.profile_tables import table_name  # noqa: E402 - after the importorskip above
from test.revision_ddl import create  # noqa: E402 - after the importorskip above

PROFILE_1 = "11111111-aaaa-bbbb-cccc-000000000001"
PROFILE_2 = "22222222-aaaa-bbbb-cccc-000000000002"


@pytest.fixture()
def db(pg_database):
    """Fresh test database + connected Database per test."""
    manager = Database(pg_database())
    try:
        assert manager.connect(quiet=True)
        _build_fixture_schema(manager)
        yield manager
    finally:
        if manager.conn is not None:
            manager.conn.close()


def _build_fixture_schema(db: Database) -> None:
    """Minimal companies + base sent tables + two profile table sets + data."""
    cur = db.conn.cursor()
    cur.execute(
        """
        CREATE TABLE companies (
            id                       SERIAL PRIMARY KEY,
            name                     TEXT,
            email                    TEXT,
            website                  TEXT,
            ceo_name                 TEXT,
            ceo_gender               TEXT,
            country                  TEXT,
            plz                      TEXT,
            city                     TEXT,
            industry                 TEXT,
            phone                    TEXT,
            address                  TEXT,
            junk_website             BOOLEAN DEFAULT FALSE,
            industry_ai_category     TEXT,
            industry_ai_subcategory  TEXT,
            source                   TEXT
        )
        """
    )
    cur.execute(
        """
        CREATE TABLE emails_sent (
            id                  SERIAL PRIMARY KEY,
            company_id          INTEGER REFERENCES companies(id),
            message_id          INTEGER,
            recipient_email     VARCHAR(255),
            recipient_name      VARCHAR(255),
            sent_at             TIMESTAMP WITHOUT TIME ZONE DEFAULT NOW(),
            status              VARCHAR(50),
            error_message       TEXT,
            exported            BOOLEAN DEFAULT FALSE,
            letter_date_1       TEXT,
            letter_date_2       TEXT,
            smtp_message_id     VARCHAR(255),
            followup_message_id VARCHAR(255),
            ki_text             TEXT
        )
        """
    )
    cur.execute(
        """
        CREATE TABLE contact_forms (
            id               SERIAL PRIMARY KEY,
            company_id       INTEGER UNIQUE REFERENCES companies(id),
            website          TEXT,
            status           VARCHAR(50),
            prepared_at      TIMESTAMP WITHOUT TIME ZONE,
            updated_at       TIMESTAMP WITHOUT TIME ZONE DEFAULT NOW()
        )
        """
    )
    cur.execute(
        """
        CREATE TABLE contact_forms_sent (
            id            SERIAL PRIMARY KEY,
            company_id    INTEGER REFERENCES companies(id),
            message_id    INTEGER,
            sent_at       TIMESTAMP WITHOUT TIME ZONE DEFAULT NOW(),
            status        VARCHAR(50),
            error_message TEXT
        )
        """
    )
    for i in range(1, 21):
        cur.execute(
            "INSERT INTO companies (name, email) VALUES (%s, %s)",
            (f"Firma {i}", f"info{i}@example.de"),
        )
    db.conn.commit()
    cur.close()

    # sent_log is created by the baseline revision in the app.
    create(db.conn, "SENT_LOG_DDL")
    db.profile_tables.ensure_profile_tables(PROFILE_1)
    db.profile_tables.ensure_profile_tables(PROFILE_2)

    tbl1 = table_name("emails_sent", PROFILE_1)
    tbl2 = table_name("emails_sent", PROFILE_2)
    frm1 = table_name("contact_forms_sent", PROFILE_1)

    cur = db.conn.cursor()
    # Profile 1: sends over the last days, including a failed row and a
    # company contacted twice (MAX(sent_at) semantics).
    rows = [
        (tbl1, 1, "sent_1", "NOW() - interval '10 days'"),
        (tbl1, 2, "sent_1", "NOW() - interval '5 days'"),
        (tbl1, 2, "sent_2", "NOW() - interval '2 days'"),
        (tbl1, 3, "failed", "NOW() - interval '1 day'"),
        (tbl2, 4, "sent_1", "NOW() - interval '7 days'"),
        (tbl2, 1, "sent_1", "NOW() - interval '3 days'"),
    ]
    for tbl, cid, status, when in rows:
        cur.execute(
            f"INSERT INTO {tbl} (company_id, sent_at, status) "
            f"VALUES (%s, {when}, %s)",
            (cid, status),
        )
    # Base-table legacy row (pre-profile era).
    cur.execute(
        "INSERT INTO emails_sent (company_id, sent_at, status) "
        "VALUES (5, NOW() - interval '30 days', 'sent_1')"
    )
    # Form send for profile 1 + a NULL-company row that must be skipped.
    cur.execute(
        f"INSERT INTO {frm1} (company_id, sent_at, status) "
        f"VALUES (6, NOW() - interval '4 days', 'sent')"
    )
    cur.execute(
        f"INSERT INTO {frm1} (company_id, sent_at, status) "
        f"VALUES (NULL, NOW(), 'sent')"
    )
    # One prepared ('ready') contact form — feeds store.has_form + watermark.
    cur.execute(
        "INSERT INTO contact_forms (company_id, website, status) "
        "VALUES (6, 'https://firma6.de', 'ready')"
    )
    db.conn.commit()
    cur.close()


def _sent_log_rows(db: Database) -> set:
    cur = db.conn.cursor()
    cur.execute(
        "SELECT profile_key, channel, src_id, company_id, sent_at, status "
        "FROM sent_log ORDER BY profile_key, channel, src_id"
    )
    rows = set(cur.fetchall())
    cur.close()
    return rows


def _source_rows(db: Database) -> set:
    """Expected sent_log content computed straight from the source tables."""
    expected = set()
    cur = db.conn.cursor()
    for base, channel in (("emails_sent", "email"), ("contact_forms_sent", "form")):
        sources = [(base, db.sent_log.BASE_KEY)]
        for tbl in db.profile_tables.get_all_profile_table_names(base):
            sources.append((tbl, tbl[len(base) + 1:]))
        for tbl, key in sources:
            cur.execute(
                f"SELECT id, company_id, sent_at, status FROM {tbl} "
                f"WHERE company_id IS NOT NULL AND sent_at IS NOT NULL"
            )
            for src_id, cid, sent_at, status in cur.fetchall():
                expected.add((key, channel, src_id, cid, sent_at, status))
    cur.close()
    return expected


# =========================================================================
# 1. Schema + backfill
# =========================================================================

class TestEnsureSentLog:
    def test_backfill_matches_sources(self, db):
        db.sent_log.ensure_sent_log()
        assert db.sent_log._ok is True
        assert _sent_log_rows(db) == _source_rows(db)
        # NULL company_id rows are excluded.
        assert all(cid is not None for (_, _, _, cid, _, _) in _sent_log_rows(db))

    def test_backfill_idempotent(self, db):
        db.sent_log.ensure_sent_log()
        first = _sent_log_rows(db)
        db.sent_log.ensure_sent_log()
        assert _sent_log_rows(db) == first

    def test_backfill_heals_external_update(self, db):
        """A followup UPDATE made by an old app version is healed on restart."""
        db.sent_log.ensure_sent_log()
        tbl1 = table_name("emails_sent", PROFILE_1)
        cur = db.conn.cursor()
        cur.execute(
            f"UPDATE {tbl1} SET status = 'sent_2', sent_at = NOW() "
            f"WHERE company_id = 1"
        )
        db.conn.commit()
        cur.close()
        assert _sent_log_rows(db) != _source_rows(db)  # diverged
        db.sent_log.ensure_sent_log()
        assert _sent_log_rows(db) == _source_rows(db)  # healed

    def test_backfill_heals_external_insert(self, db):
        """Rows inserted by an old app version appear after the next start."""
        db.sent_log.ensure_sent_log()
        tbl2 = table_name("emails_sent", PROFILE_2)
        cur = db.conn.cursor()
        cur.execute(
            f"INSERT INTO {tbl2} (company_id, sent_at, status) "
            f"VALUES (9, NOW(), 'sent_1')"
        )
        db.conn.commit()
        cur.close()
        db.sent_log.ensure_sent_log()
        assert _sent_log_rows(db) == _source_rows(db)

    def test_available_probe_without_ensure(self, db):
        """A worker connection (no startup heal) sees the table lazily."""
        db.sent_log.ensure_sent_log()
        worker = Database(dict(db.config))
        assert worker.connect(quiet=True)
        try:
            assert worker.sent_log._ok is None
            assert worker.sent_log.available() is True
        finally:
            worker.conn.close()


# =========================================================================
# 2. Mirrored write / update / delete paths
# =========================================================================

class TestMirroredWrites:
    def test_mark_email_sent_mirrors(self, db):
        db.sent_log.ensure_sent_log()
        eid = db.sending.mark_email_sent(
            company_id=7,
            recipient_email="x@example.de",
            recipient_name="Firma 7",
            status="sent_1",
            profile_name=PROFILE_1,
        )
        assert _sent_log_rows(db) == _source_rows(db)
        key = db.sent_log.profile_key(PROFILE_1)
        assert any(
            r[:4] == (key, "email", eid, 7) for r in _sent_log_rows(db)
        )

    def test_mark_email_sent_failed_replacement(self, db):
        """DELETE-failed-then-INSERT is mirrored (no stale failed events)."""
        db.sent_log.ensure_sent_log()
        db.sending.mark_email_sent(
            company_id=8, recipient_email="a@b.de", recipient_name="F8",
            status="failed", error_message="boom", profile_name=PROFILE_1,
        )
        db.sending.mark_email_sent(
            company_id=8, recipient_email="a@b.de", recipient_name="F8",
            status="sent_1", profile_name=PROFILE_1,
        )
        assert _sent_log_rows(db) == _source_rows(db)
        key = db.sent_log.profile_key(PROFILE_1)
        statuses = [
            r[5] for r in _sent_log_rows(db)
            if r[0] == key and r[1] == "email" and r[3] == 8
        ]
        assert statuses == ["sent_1"]

    def test_mark_followup_sent_updates_event(self, db):
        db.sent_log.ensure_sent_log()
        db.sending.mark_followup_sent(
            company_id=2,
            recipient_email="c2@example.de",
            recipient_name="Firma 2",
            smtp_message_id="<fu@x>",
            original_message_id="<orig@x>",
            letter_date_1="01.07.2026",
            letter_date_2="08.07.2026",
            profile_name=PROFILE_1,
        )
        assert _sent_log_rows(db) == _source_rows(db)

    def test_mark_followup_sent_insert_fallback(self, db):
        """No sent_1 row exists → INSERT path must also be mirrored."""
        db.sent_log.ensure_sent_log()
        db.sending.mark_followup_sent(
            company_id=10,
            recipient_email="c10@example.de",
            recipient_name="Firma 10",
            smtp_message_id="<fu10@x>",
            original_message_id="",
            letter_date_1="01.07.2026",
            letter_date_2="08.07.2026",
            profile_name=PROFILE_2,
        )
        assert _sent_log_rows(db) == _source_rows(db)

    def test_update_email_status_mirrors(self, db):
        db.sent_log.ensure_sent_log()
        eid = db.sending.mark_email_sent(
            company_id=11, recipient_email="r@x.de", recipient_name="F11",
            status="sent_1", smtp_message_id="<m11@x>", profile_name=PROFILE_1,
        )
        db.sending.update_email_status(eid, "in_process", profile_name=PROFILE_1)
        assert _sent_log_rows(db) == _source_rows(db)

    def test_form_writes_mirror(self, db):
        db.sent_log.ensure_sent_log()
        db.forms.mark_form_result_atomic(
            company_id=12, status="sent", profile_name=PROFILE_1,
        )
        db.forms.mark_form_result_atomic(
            company_id=13, status="failed", error_message="captcha",
            profile_name=PROFILE_2,
        )
        # Skip statuses must not create events.
        db.forms.mark_form_result_atomic(
            company_id=14, status="skipped_no_form", profile_name=PROFILE_1,
        )
        assert _sent_log_rows(db) == _source_rows(db)

    def test_release_test_campaign_mirrors(self, db):
        create(db.conn, "SCHEDULED_DDL")
        db.sent_log.ensure_sent_log()
        campaign_id = db.scheduled.create_scheduled_campaign(
            profile_id=PROFILE_1,
            profile_name="P1",
            name="test run",
            scheduled_date="2026-07-11",
            time_start="09:00",
            time_end="17:00",
            is_test=True,
        )
        db.scheduled.add_companies_to_scheduled_campaign(campaign_id, [1, 2])
        db.scheduled.release_test_campaign(campaign_id)
        assert _sent_log_rows(db) == _source_rows(db)
        key = db.sent_log.profile_key(PROFILE_1)
        assert not any(
            r[0] == key and r[3] in (1, 2) for r in _sent_log_rows(db)
        )

    def test_block_scheduled_company_mirrors(self, db):
        create(db.conn, "SCHEDULED_DDL")
        db.sent_log.ensure_sent_log()
        db.sending.mark_email_sent(
            company_id=15, recipient_email="r@x.de", recipient_name="F15",
            status="failed", error_message="x", profile_name=PROFILE_1,
        )
        campaign_id = db.scheduled.create_scheduled_campaign(
            profile_id=PROFILE_1,
            profile_name="P1",
            name="blk",
            scheduled_date="2026-07-11",
            time_start="09:00",
            time_end="17:00",
        )
        db.scheduled.add_companies_to_scheduled_campaign(campaign_id, [15])
        db.scheduled.block_scheduled_company(campaign_id, 15)
        assert _sent_log_rows(db) == _source_rows(db)

    def test_block_never_mailed_company_writes_blocked_row(self, db):
        """A reserved firm has no row to harden — block must still exclude it."""
        create(db.conn, "SCHEDULED_DDL")
        db.sent_log.ensure_sent_log()
        campaign_id = db.scheduled.create_scheduled_campaign(
            profile_id=PROFILE_1, profile_name="P1", name="blk2",
            scheduled_date="2026-07-11", time_start="09:00", time_end="17:00",
        )
        db.scheduled.add_companies_to_scheduled_campaign(campaign_id, [16])
        db.scheduled.block_scheduled_company(campaign_id, 16)
        tbl = table_name("emails_sent", PROFILE_1)
        cur = db.conn.cursor()
        cur.execute(f"SELECT status FROM {tbl} WHERE company_id = 16")
        assert [r[0] for r in cur.fetchall()] == ["blocked"]
        cur.close()
        assert _sent_log_rows(db) == _source_rows(db)
        # A second block adds nothing.
        db.scheduled.block_scheduled_company(campaign_id, 16)
        cur = db.conn.cursor()
        cur.execute(f"SELECT COUNT(*) FROM {tbl} WHERE company_id = 16")
        assert cur.fetchone()[0] == 1
        cur.close()

    def _followup(self, db, eid, company_id):
        return db.sending.mark_followup_sent(
            company_id=company_id, recipient_email="r@x.de", recipient_name="F",
            smtp_message_id="<fu@x>", original_message_id="<o@x>",
            letter_date_1="01.07.2026", letter_date_2="08.07.2026",
            profile_name=PROFILE_1, email_sent_id=eid,
        )

    def test_followup_for_replied_row_keeps_status_and_adds_no_row(self, db):
        """Reply detected while the followup was on its way: no phantom sent_2."""
        db.sent_log.ensure_sent_log()
        eid = db.sending.mark_email_sent(
            company_id=12, recipient_email="r@x.de", recipient_name="F12",
            status="sent_1", smtp_message_id="<m12@x>", profile_name=PROFILE_1,
        )
        db.sending.update_email_status(eid, "in_process", profile_name=PROFILE_1)
        assert self._followup(db, eid, 12) == eid
        tbl = table_name("emails_sent", PROFILE_1)
        cur = db.conn.cursor()
        cur.execute(
            f"SELECT status, followup_message_id FROM {tbl} WHERE company_id = 12"
        )
        assert cur.fetchall() == [("in_process", "<fu@x>")]
        cur.close()
        assert _sent_log_rows(db) == _source_rows(db)

    def test_followup_updates_exactly_the_given_row(self, db):
        create(db.conn, "SCHEDULED_DDL")
        db.sent_log.ensure_sent_log()
        older = db.sending.mark_email_sent(
            company_id=13, recipient_email="a@x.de", recipient_name="F13",
            status="sent_1", smtp_message_id="<a@x>", profile_name=PROFILE_1,
        )
        tbl = table_name("emails_sent", PROFILE_1)
        cur = db.conn.cursor()
        # A second, newer sent_1 row for the same firm (another address).
        cur.execute(
            f"INSERT INTO {tbl} (company_id, recipient_email, sent_at, status, "
            f"smtp_message_id) VALUES (13, 'b@x.de', NOW() + interval '1 hour', "
            f"'sent_1', '<b@x>') RETURNING id"
        )
        newer = cur.fetchone()[0]
        db.conn.commit()
        self._followup(db, older, 13)
        cur.execute(f"SELECT id, status FROM {tbl} WHERE company_id = 13 ORDER BY id")
        assert dict(cur.fetchall()) == {older: "sent_2", newer: "sent_1"}
        cur.close()
        assert db.sending.get_email_status(older, profile_name=PROFILE_1) == "sent_2"


# =========================================================================
# 2a. Release test sends by recipient address
# =========================================================================

TEST_ADDR = "tester@lcp-test.de"


class TestReleaseByRecipient:
    """count_/delete_sends_to_recipient across profiles, base table and sent_log."""

    @staticmethod
    def _seed(db) -> None:
        """Send to the test address from both profiles plus the base table."""
        db.sent_log.ensure_sent_log()
        db.sending.mark_email_sent(
            company_id=10, recipient_email=TEST_ADDR, recipient_name="F10",
            status="sent_1", profile_name=PROFILE_1,
        )
        db.sending.mark_email_sent(
            company_id=11, recipient_email=TEST_ADDR.upper(), recipient_name="F11",
            status="sent_1", profile_name=PROFILE_1,
        )
        db.sending.mark_email_sent(
            company_id=12, recipient_email=f"  {TEST_ADDR}  ", recipient_name="F12",
            status="sent_1", profile_name=PROFILE_2,
        )
        db.sending.mark_email_sent(
            company_id=13, recipient_email="real@kunde.de", recipient_name="F13",
            status="sent_1", profile_name=PROFILE_1,
        )
        cur = db.conn.cursor()
        cur.execute(
            "INSERT INTO emails_sent (company_id, recipient_email, sent_at, status) "
            "VALUES (14, %s, NOW(), 'sent_1')",
            (TEST_ADDR,),
        )
        db.conn.commit()
        cur.close()
        db.sent_log.ensure_sent_log()  # backfill the hand-written base row

    def test_count_is_case_and_space_insensitive(self, db):
        self._seed(db)
        counts = db.sending.count_sends_to_recipient(f"  {TEST_ADDR.upper()} ")
        assert counts[db.sent_log.profile_key(PROFILE_1)] == 2
        assert counts[db.sent_log.profile_key(PROFILE_2)] == 1
        assert counts[db.sent_log.BASE_KEY] == 1
        assert sum(counts.values()) == 4

    def test_delete_removes_rows_and_sent_log(self, db):
        self._seed(db)
        deleted = db.sending.delete_sends_to_recipient(TEST_ADDR)
        assert sum(deleted.values()) == 4
        assert db.sending.count_sends_to_recipient(TEST_ADDR) == {}
        # sent_log must not keep the deleted events — ensure_sent_log() only
        # upserts, so a leftover row would block the company forever.
        assert _sent_log_rows(db) == _source_rows(db)
        assert not any(r[3] in (10, 11, 12, 14) for r in _sent_log_rows(db))

    def test_unrelated_recipient_survives(self, db):
        self._seed(db)
        db.sending.delete_sends_to_recipient(TEST_ADDR)
        assert db.sending.count_sends_to_recipient("real@kunde.de") == {
            db.sent_log.profile_key(PROFILE_1): 1
        }
        assert 13 in db.filter_data.load_sent_history_all_profiles()

    def test_released_companies_leave_sent_history(self, db):
        self._seed(db)
        assert 10 in db.filter_data.load_sent_history(PROFILE_1)
        db.sending.delete_sends_to_recipient(TEST_ADDR)
        history = db.filter_data.load_sent_history_all_profiles()
        assert not {10, 11, 12, 14} & set(history)

    def test_forms_are_never_touched(self, db):
        self._seed(db)
        frm1 = table_name("contact_forms_sent", PROFILE_1)
        before = db.read(f"SELECT COUNT(*) FROM {frm1}")[0][0]
        db.sending.delete_sends_to_recipient(TEST_ADDR)
        after = db.read(f"SELECT COUNT(*) FROM {frm1}")[0][0]
        assert after == before

    def test_legacy_table_without_recipient_column_is_skipped(self, db):
        """A hand-made emails_sent_* table lacking recipient_email must not
        abort the DELETE pass (regression: 'Spalte recipient_email existiert
        nicht' rolled the whole release back)."""
        self._seed(db)
        cur = db.conn.cursor()
        cur.execute(
            "CREATE TABLE emails_sent_testprofile ("
            " id SERIAL PRIMARY KEY, company_id INTEGER, "
            " sent_at TIMESTAMP DEFAULT NOW(), status VARCHAR(50))"
        )
        cur.execute(
            "INSERT INTO emails_sent_testprofile (company_id, status) "
            "VALUES (10, 'sent_1')"
        )
        db.conn.commit()
        cur.close()

        counts = db.sending.count_sends_to_recipient(TEST_ADDR)
        assert "testprofile" not in counts
        deleted = db.sending.delete_sends_to_recipient(TEST_ADDR)
        assert sum(deleted.values()) == 4
        assert db.sending.count_sends_to_recipient(TEST_ADDR) == {}
        # The unreadable table keeps its row — untouched, not an error.
        assert db.read("SELECT COUNT(*) FROM emails_sent_testprofile")[0][0] == 1

    @pytest.mark.parametrize("bad", ["", "   ", "not-an-email", None])
    def test_invalid_address_rejected(self, db, bad):
        with pytest.raises(ValueError):
            db.sending.count_sends_to_recipient(bad)
        with pytest.raises(ValueError):
            db.sending.delete_sends_to_recipient(bad)


# =========================================================================
# 2b. Cross-profile dashboard stats
# =========================================================================

class TestCrossProfileStats:
    @staticmethod
    def _controller(db):
        from controllers.stats_controller import StatsController

        return StatsController(db, config=None, profile_name=PROFILE_1)

    @staticmethod
    def _legacy(ctrl):
        return {
            "sent_today": ctrl.get_sent_today_all_profiles(),
            "total_sent": ctrl.get_total_sent_all_profiles(),
            "forms_sent": ctrl.get_forms_sent_all_profiles(),
            "success_rate": ctrl.get_success_rate_today_all_profiles(),
        }

    def _drop_null_row(self, db):
        """Remove the fixture's NULL-company form row (see divergence test)."""
        frm1 = table_name("contact_forms_sent", PROFILE_1)
        cur = db.conn.cursor()
        cur.execute(f"DELETE FROM {frm1} WHERE company_id IS NULL")
        db.conn.commit()
        cur.close()

    def test_fast_matches_legacy_unions(self, db):
        self._drop_null_row(db)
        db.sent_log.ensure_sent_log()
        # Today's activity across both profiles + one form.
        db.sending.mark_email_sent(
            company_id=1, recipient_email="a@x.de", recipient_name="F1",
            status="sent_1", profile_name=PROFILE_1,
        )
        db.sending.mark_email_sent(
            company_id=2, recipient_email="b@x.de", recipient_name="F2",
            status="failed", error_message="x", profile_name=PROFILE_2,
        )
        db.forms.mark_form_result_atomic(company_id=3, status="sent", profile_name=PROFILE_1)

        fast = db.stats.get_cross_profile_dashboard_stats()
        assert fast is not None
        assert fast == self._legacy(self._controller(db))
        assert fast["sent_today"] >= 2  # both today's emails, incl. failed
        assert fast["forms_sent"] >= 1

    def test_controller_fast_and_fallback_agree(self, db):
        self._drop_null_row(db)
        create(db.conn, "SCHEDULED_DDL")  # app_stats for waited_today_sec
        db.sent_log.ensure_sent_log()
        ctrl = self._controller(db)

        db.sent_log._ok = True
        fast = ctrl.get_dashboard_stats_all_profiles()
        db.sent_log._ok = False
        legacy = ctrl.get_dashboard_stats_all_profiles()
        db.sent_log._ok = True
        assert fast == legacy

    def test_null_company_rows_documented_divergence(self, db):
        """Legacy UNION counts broken NULL-company rows; sent_log does not.

        The fixture contains one contact_forms_sent row with company_id NULL
        and status 'sent'. This is the single intentional divergence — see
        the get_cross_profile_dashboard_stats docstring.
        """
        db.sent_log.ensure_sent_log()
        fast = db.stats.get_cross_profile_dashboard_stats()
        legacy = self._legacy(self._controller(db))
        assert legacy["forms_sent"] - fast["forms_sent"] == 1
        for key in ("sent_today", "total_sent", "success_rate"):
            assert fast[key] == legacy[key]


# =========================================================================
# 2c. Store snapshot: watermark + disk cache cycle (Phase: fast cold start)
# =========================================================================

class TestStoreSnapshotPG:
    def test_watermark_none_without_column(self, db):
        """Without the watermark column the query fails safely → None."""
        assert db.filter_data.get_store_watermark() is None

    def test_watermark_reacts_to_all_sources(self, db):
        create(db.conn, "WATERMARK_DDL", "WATERMARK_TRIGGER_DDL")
        wm0 = db.filter_data.get_store_watermark()
        assert wm0 is not None

        cur = db.conn.cursor()
        # Company UPDATE → trigger bumps updated_at.
        cur.execute("UPDATE companies SET name = 'Umbenannt' WHERE id = 1")
        db.conn.commit()
        wm1 = db.filter_data.get_store_watermark()
        assert wm1 != wm0
        # Company INSERT → count + max id change.
        cur.execute("INSERT INTO companies (name) VALUES ('Neu GmbH')")
        db.conn.commit()
        wm2 = db.filter_data.get_store_watermark()
        assert wm2 != wm1
        # contact_forms ready-set change.
        cur.execute(
            "INSERT INTO contact_forms (company_id, website, status) "
            "VALUES (7, 'https://firma7.de', 'ready')"
        )
        db.conn.commit()
        assert db.filter_data.get_store_watermark() != wm2
        cur.close()

    def test_snapshot_cycle_hit_and_invalidation(self, db, tmp_path, monkeypatch):
        import database.store_snapshot as snap

        create(db.conn, "WATERMARK_DDL", "WATERMARK_TRIGGER_DDL")

        # 1st load: full build + snapshot write.
        store1 = snap.load_or_build_store(db, tmp_path)
        assert store1.n == 20
        assert (tmp_path / "company_store.npz").exists()
        assert (tmp_path / "company_store.meta.json").exists()
        # Fixture: company 6 has a ready form.
        row6 = int(store1.rows_for_ids([6])[0])
        assert bool(store1.has_form[row6])

        # 2nd load: MUST come from disk — a rebuild would blow up here.
        def _boom(_db):
            raise AssertionError("full DB build ran despite fresh snapshot")

        monkeypatch.setattr(snap, "build_store_from_db", _boom)
        store2 = snap.load_or_build_store(db, tmp_path)
        assert store2.n == store1.n
        monkeypatch.undo()

        # Data change (junk flag update) → watermark moves → rebuild.
        cur = db.conn.cursor()
        cur.execute("UPDATE companies SET name = 'X' WHERE id = 2")
        db.conn.commit()
        cur.close()
        store3 = snap.load_or_build_store(db, tmp_path)
        assert store3.n == 20

        # And the fresh snapshot is valid again.
        monkeypatch.setattr(snap, "build_store_from_db", _boom)
        assert snap.load_or_build_store(db, tmp_path).n == 20

    def test_snapshot_ignored_for_other_database(self, db, tmp_path):
        """A snapshot written for one DB identity is not reused for another."""
        import database.store_snapshot as snap

        create(db.conn, "WATERMARK_DDL", "WATERMARK_TRIGGER_DDL")
        snap.load_or_build_store(db, tmp_path)
        meta = (tmp_path / "company_store.meta.json").read_text(encoding="utf-8")
        assert db.config["dbname"] in meta

        other = Database({**db.config, "dbname": "some_other_db"})
        other.conn = db.conn  # same live connection, different identity
        store = snap.load_or_build_store(other, tmp_path)
        assert store.n == 20  # rebuilt from DB, not served from foreign snapshot
        other.conn = None


# =========================================================================
# 3. Read parity: sent_log fast path vs legacy UNION fallback
# =========================================================================

class TestReadParity:
    @staticmethod
    def _both_paths(db, fn, *args):
        db.sent_log._ok = True
        fast = fn(*args)
        db.sent_log._ok = False
        legacy = fn(*args)
        db.sent_log._ok = True
        return fast, legacy

    def test_load_sent_history_parity(self, db):
        db.sent_log.ensure_sent_log()
        for profile in (PROFILE_1, PROFILE_2):
            fast, legacy = self._both_paths(db, db.filter_data.load_sent_history, profile)
            assert fast == legacy
        assert db.filter_data.load_sent_history(PROFILE_1)  # non-empty fixture

    def test_load_sent_history_all_profiles_parity(self, db):
        db.sent_log.ensure_sent_log()
        fast, legacy = self._both_paths(db, db.filter_data.load_sent_history_all_profiles)
        assert fast == legacy
        # MAX across profiles: company 1 contacted by both profiles → newest wins.
        cur = db.conn.cursor()
        tbl2 = table_name("emails_sent", PROFILE_2)
        cur.execute(f"SELECT MAX(sent_at) FROM {tbl2} WHERE company_id = 1")
        newest = cur.fetchone()[0]
        cur.close()
        assert fast[1] == newest

    def test_parity_after_mutations(self, db):
        """Full mutation storm, then both read paths must still agree."""
        create(db.conn, "SCHEDULED_DDL")
        db.sent_log.ensure_sent_log()
        db.sending.mark_email_sent(
            company_id=16, recipient_email="a@b.de", recipient_name="F16",
            status="sent_1", profile_name=PROFILE_2,
        )
        db.sending.mark_followup_sent(
            company_id=2, recipient_email="c@d.de", recipient_name="F2",
            smtp_message_id="<f@x>", original_message_id="<o@x>",
            letter_date_1="01.07.2026", letter_date_2="08.07.2026",
            profile_name=PROFILE_1,
        )
        db.forms.mark_form_result_atomic(company_id=17, status="sent", profile_name=PROFILE_1)
        db.sending.delete_sends_to_recipient("a@b.de")

        fast_all, legacy_all = self._both_paths(db, db.filter_data.load_sent_history_all_profiles)
        assert fast_all == legacy_all
        for profile in (PROFILE_1, PROFILE_2, None):
            fast, legacy = self._both_paths(db, db.filter_data.load_sent_history, profile)
            assert fast == legacy


# =========================================================================
# Scheduled followups — due check uses this PC's clock, not the server's
# =========================================================================

class TestFollowupDue:
    def test_due_uses_local_date_and_time(self, db):
        from datetime import date, datetime, timedelta

        create(db.conn, "SCHEDULED_DDL")
        today = date.today().isoformat()
        early = db.followups.create_scheduled_followup(
            campaign_id=None, profile_id=PROFILE_1, profile_name="P1",
            scheduled_date=today, time_start="00:00",
        )
        late = db.followups.create_scheduled_followup(
            campaign_id=None, profile_id=PROFILE_1, profile_name="P1",
            scheduled_date=today, time_start="23:59",
        )
        tomorrow = db.followups.create_scheduled_followup(
            campaign_id=None, profile_id=PROFILE_1, profile_name="P1",
            scheduled_date=(date.today() + timedelta(days=1)).isoformat(),
            time_start="00:00",
        )
        due = {fu["id"] for fu in db.followups.get_pending_followups_due()}
        assert early in due
        assert tomorrow not in due
        if datetime.now().strftime("%H:%M") < "23:59":
            assert late not in due


class TestFollowupLastError:
    """Why a followup failed stays visible until it is rescheduled."""

    def test_reason_kept_and_cleared_by_reschedule(self, db):
        from controllers.scheduled_followup_controller import (
            ScheduledFollowupController,
        )

        create(db.conn, "SCHEDULED_DDL")
        ctrl = ScheduledFollowupController(db)
        fid = db.followups.create_scheduled_followup(
            campaign_id=None, profile_id=PROFILE_1, profile_name="P1",
            scheduled_date="2026-09-22", time_start="09:00",
        )
        ctrl.mark_failed(fid, reason="reply mailbox not set up: replies go to x@y.de")
        row = db.followups.get_scheduled_followup(fid)
        assert row["status"] == "failed"
        assert row["last_error"].startswith("reply mailbox not set up")

        ctrl.reschedule(fid, "2026-09-23")
        row = db.followups.get_scheduled_followup(fid)
        assert row["status"] == "pending" and row["last_error"] is None


class TestFirstSentAt:
    """The day email_1 went out — what workers.reply_scanner searches from.

    mark_followup_sent moves ``sent_at`` to the followup's time. While that
    was the only date stored, a scan of a followed-up row could not look back
    past the followup, so a reply that arrived before it (and was missed, e.g.
    while the reply mailbox was still misconfigured) stayed unfindable.
    """

    def test_backfilled_on_migration_and_kept_through_the_followup(self, db):
        tbl = table_name("emails_sent", PROFILE_1)
        cur = db.conn.cursor()
        # An old installation: the column does not exist yet.
        cur.execute(f"ALTER TABLE {tbl} DROP COLUMN IF EXISTS first_sent_at")
        cur.execute(
            f"INSERT INTO {tbl} (company_id, recipient_email, sent_at, status, "
            f"smtp_message_id) VALUES (5, 'info5@example.de', "
            f"NOW() - interval '21 days', 'sent_1', '<legacy@x.de>') RETURNING id"
        )
        legacy = cur.fetchone()[0]
        db.conn.commit()
        cur.close()

        # The first read migrates the table and backfills the legacy row.
        rows = {r["id"]: r for r in db.sending.get_pending_emails(profile_name=PROFILE_1)}
        assert rows[legacy]["first_sent_at"] == rows[legacy]["sent_at"]
        email_1_day = rows[legacy]["first_sent_at"]

        db.sending.mark_followup_sent(
            company_id=5, recipient_email="info5@example.de",
            recipient_name="Firma 5", smtp_message_id="<followup@x.de>",
            original_message_id="<legacy@x.de>", letter_date_1="01.09.2026",
            letter_date_2="08.09.2026", profile_name=PROFILE_1,
            email_sent_id=legacy,
        )
        pending = db.sending.get_pending_emails(profile_name=PROFILE_1)
        after = {r["id"]: r for r in pending}[legacy]
        assert after["status"] == "sent_2"
        assert after["followup_message_id"] == "<followup@x.de>"
        assert after["first_sent_at"] == email_1_day      # email_1's day survives
        assert after["sent_at"] > after["first_sent_at"]  # sent_at is the followup's
