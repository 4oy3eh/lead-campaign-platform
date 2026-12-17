"""A firm without a letter text is filed failed only on its third day.

The rule: a firm whose AI letter text fails is never filed
failed on its first bad day. It gets nothing, keeps no row in ``emails_sent``,
stays reserved for „Neu planen“ and is tried again on another day; on the
third DISTINCT day it is filed failed with its reason. Website problems count like
AI errors. A pause (no AI entry can answer, ten minutes of outage, three AI
failures in a row) never counts a day, and neither does Test Mode. A sent mail
forgets the firm's days.

The first part runs the worker on an in-memory day store
(``test_llm_waits.KiDays``); the second runs scheduled campaigns on the
PostgreSQL test server with Reschedule in between. Firms, keys and addresses
are synthetic; nothing is sent.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from shared.i18n import get_i18n, tr
from shared.i18n_keys import K
from shared.ki_text_failures import KI_TEXT_DAYS, WebsiteFetchError, ki_text_reason
from shared.llm.errors import AllEntriesOut, ErrorKind, LLMError
from test import test_live_safety_switches as live
from test.repo_helpers import PROFILE_A, add_company, query
from test.test_llm_waits import _campaign

DAY_1, DAY_2, DAY_3 = date(2026, 12, 9), date(2026, 12, 10), date(2026, 12, 14)

#: The app, its profiles and the tabs (``test_live_safety_switches``).
app = live.app


def _blocked() -> WebsiteFetchError:
    return WebsiteFetchError("HTTP 403 (WAF/bot protection) https://firma1.example",
                             http_code=1001)


def _worker_run(make_config, monkeypatch, fail, firms: int = 2) -> SimpleNamespace:
    """A campaign whose firm 1 fails as *fail* returns (None: written)."""

    def generate(name: str) -> str:
        error = fail() if name == "Firma 1" else None
        if error is not None:
            raise error
        return "Ein Absatz."

    seen = _campaign(make_config, monkeypatch, generate, firms)
    seen.status, seen.stats = [], []
    seen.worker.status_changed.connect(seen.status.append)
    seen.worker.finished_stats.connect(seen.stats.append)
    return seen


def _run_on(seen: SimpleNamespace, day: date) -> None:
    """Run the campaign on *day*; the counts start at 0, as in each new run of the app."""
    worker = seen.worker
    worker.sent_count = worker.failed_count = worker.left_count = worker.ai_left_count = 0
    seen.clock.day = day
    worker.run()


# --------------------------------------------------------------------------- #
# The worker
# --------------------------------------------------------------------------- #

def test_the_first_bad_day_leaves_the_firm_sendable(make_config, monkeypatch):
    seen = _worker_run(make_config, monkeypatch, _blocked)
    _run_on(seen, DAY_1)
    assert (seen.failed, seen.sent, seen.days.counted) == ([], ["Firma 2"], [1])
    reason = tr(K.campaign.ki_reason_website_unreachable)
    assert tr(K.campaign.ki_text_left, company="Firma 1", reason=reason, n=1) in seen.status
    assert seen.stats[0]["ai_left"] == 1
    assert seen.stats[0]["failed"] == 0
    assert seen.status[-1] == tr(K.campaign.completed_with_ai_left, left=1)


def test_the_same_day_again_is_still_day_one(make_config, monkeypatch):
    seen = _worker_run(make_config, monkeypatch, _blocked)
    _run_on(seen, DAY_1)
    _run_on(seen, DAY_1)
    reason = tr(K.campaign.ki_reason_website_unreachable)
    day_one = tr(K.campaign.ki_text_left, company="Firma 1", reason=reason, n=1)
    assert seen.status.count(day_one) == 2
    assert seen.failed == []


def test_the_third_distinct_day_files_the_firm_failed(make_config, monkeypatch):
    seen = _worker_run(make_config, monkeypatch, lambda: LLMError(ErrorKind.TIMEOUT, "Read"))
    for day in (DAY_1, DAY_2):
        _run_on(seen, day)
    assert seen.failed == []
    reason = tr(K.campaign.ki_reason_timeout)
    assert tr(K.campaign.ki_text_left, company="Firma 1", reason=reason, n=2) in seen.status
    _run_on(seen, DAY_3)
    assert seen.failed == [("Firma 1", tr(K.campaign.ki_text_failed_three_days, reason=reason))]
    skipped = tr(K.campaign.ki_text_skipped_three_days, company="Firma 1", reason=reason)
    assert skipped in seen.status
    assert not any("Skipping" in line for line in seen.status)
    assert seen.stats[-1]["ai_left"] == 0
    assert seen.stats[-1]["failed"] == 1


def test_a_text_after_two_bad_days_is_sent_and_the_days_are_forgotten(
    make_config, monkeypatch
):
    failing = [True]
    seen = _worker_run(make_config, monkeypatch,
                       lambda: _blocked() if failing[0] else None)
    _run_on(seen, DAY_1)
    _run_on(seen, DAY_2)
    failing[0] = False
    _run_on(seen, DAY_3)
    assert seen.failed == []
    assert seen.sent.count("Firma 1") == 1
    assert 1 in seen.days.cleared
    assert not {row for row in seen.days.rows if row[1] == 1}


@pytest.mark.parametrize("pause", [
    lambda: AllEntriesOut(LLMError(ErrorKind.QUOTA_DAY, code=429), None),
    lambda: LLMError(ErrorKind.STALLED),
], ids=["all-entries-out", "stalled"])
def test_a_pause_never_counts_a_day(make_config, monkeypatch, pause):
    pending = [pause()]
    seen = _worker_run(make_config, monkeypatch, lambda: pending.pop() if pending else None)
    _run_on(seen, DAY_1)
    assert (seen.days.counted, seen.failed) == ([], [])
    assert seen.sent == ["Firma 1", "Firma 2"]


def test_the_firm_held_by_three_failures_in_a_row_counts_no_day_for_the_pause(
    make_config, monkeypatch
):
    """The pause holds firm 3; only its failure after Resume counts a day."""
    timeout = LLMError(ErrorKind.TIMEOUT, "Read")
    errors = [timeout, timeout, timeout, LLMError(ErrorKind.REFUSED, "no")]

    def generate(_name: str) -> str:
        if errors:
            raise errors.pop(0)
        return "Ein Absatz."

    seen = _campaign(make_config, monkeypatch, generate, 4)
    seen.worker.run()
    assert seen.event.waits == 1
    assert seen.days.counted == [1, 2, 3]
    assert seen.generated == ["Firma 1", "Firma 2", "Firma 3", "Firma 3", "Firma 4"]
    assert (seen.failed, seen.sent) == ([], ["Firma 4"])


def test_test_mode_never_records_a_day(make_config, monkeypatch):
    seen = _worker_run(make_config, monkeypatch, _blocked)
    seen.worker.test_mode, seen.worker.test_email = True, "test@sender.example"
    for day in (DAY_1, DAY_2, DAY_3, DAY_3):
        _run_on(seen, day)
    assert (seen.days.counted, seen.days.cleared, seen.failed) == ([], [], [])
    assert [stats["ai_left"] for stats in seen.stats] == [1, 1, 1, 1]


def test_a_day_that_cannot_be_written_leaves_the_firm_instead_of_filing_it(
    make_config, monkeypatch, caplog
):
    seen = _worker_run(make_config, monkeypatch, _blocked)

    def database_gone(*_args: object) -> int:
        raise ConnectionError("server closed the connection")

    seen.days.record_ki_text_failure = database_gone
    for day in (DAY_1, DAY_2, DAY_3):
        _run_on(seen, day)
    assert seen.failed == []
    assert [stats["ai_left"] for stats in seen.stats] == [1, 1, 1]
    assert "Could not record the failed AI-text day of Firma 1" in caplog.text
    # The day count is unknown: the line names no day („Tag 1 von 3“).
    reason = tr(K.campaign.ki_reason_website_unreachable)
    day_one = tr(K.campaign.ki_text_left, company="Firma 1", reason=reason, n=1)
    assert day_one not in seen.status
    no_day = tr(K.campaign.ki_text_left_no_day, company="Firma 1", reason=reason)
    assert seen.status.count(no_day) == 3


def test_the_firm_filed_on_its_third_day_starts_again_from_day_one(make_config, monkeypatch):
    """Released by the user after it was filed, a new failure is its first day."""
    seen = _worker_run(make_config, monkeypatch, _blocked)
    for day in (DAY_1, DAY_2, DAY_3):
        _run_on(seen, day)
    assert [name for name, _ in seen.failed] == ["Firma 1"]
    assert 1 in seen.days.cleared
    assert not {row for row in seen.days.rows if row[1] == 1}
    seen.status.clear()
    _run_on(seen, DAY_3 + timedelta(days=1))
    reason = tr(K.campaign.ki_reason_website_unreachable)
    assert tr(K.campaign.ki_text_left, company="Firma 1", reason=reason, n=1) in seen.status
    assert len(seen.failed) == 1


def test_the_days_stay_when_the_failed_row_cannot_be_written(make_config, monkeypatch):
    """Without its failed row the firm is not filed, so its three days must stay."""
    seen = _worker_run(make_config, monkeypatch, _blocked)
    seen.worker._save_failed = lambda company, error: (  # the failed row is lost
        seen.failed.append((company["firma"], error)) or False)
    for day in (DAY_1, DAY_2, DAY_3):
        _run_on(seen, day)
    assert [name for name, _ in seen.failed] == ["Firma 1"]
    assert 1 not in seen.days.cleared
    assert len({row for row in seen.days.rows if row[1] == 1}) == 3


# --------------------------------------------------------------------------- #
# The 30-day window, on PostgreSQL
# --------------------------------------------------------------------------- #

def _on_postgres(seen: SimpleNamespace, db: object) -> None:
    """Let the worker write its days to *db* (firms 1 and 2, profile A)."""
    for company_id in (1, 2):
        assert add_company(db, name=f"Firma {company_id}") == company_id
    seen.worker.db = seen.worker._shared_db = db
    seen.worker.profile_name = PROFILE_A


def test_days_older_than_30_days_do_not_count(make_config, monkeypatch, pg_core_db):
    """Days 1, 2 and 40: on day 40 the firm is on its first day again, not filed."""
    seen = _worker_run(make_config, monkeypatch, _blocked)
    _on_postgres(seen, pg_core_db)
    for offset in (0, 1, 39):
        _run_on(seen, DAY_1 + timedelta(days=offset))
    assert seen.failed == []
    reason = tr(K.campaign.ki_reason_website_unreachable)
    assert seen.status.count(
        tr(K.campaign.ki_text_left, company="Firma 1", reason=reason, n=1)) == 2


def test_three_days_within_30_file_the_firm_and_clear_its_days(
    make_config, monkeypatch, pg_core_db
):
    seen = _worker_run(make_config, monkeypatch, _blocked)
    _on_postgres(seen, pg_core_db)
    for offset in (0, 14, 29):
        _run_on(seen, DAY_1 + timedelta(days=offset))
    assert [name for name, _ in seen.failed] == ["Firma 1"]
    assert query(pg_core_db, "SELECT COUNT(*) FROM ki_text_failures") == [(0,)]


@pytest.mark.parametrize(("utc", "berlin"), [
    (datetime(2026, 7, 1, 23, 30, tzinfo=timezone.utc), date(2026, 7, 2)),  # CEST, +2
    (datetime(2026, 7, 1, 22, 30, tzinfo=timezone.utc), date(2026, 7, 2)),
    (datetime(2026, 7, 1, 21, 30, tzinfo=timezone.utc), date(2026, 7, 1)),
    (datetime(2026, 1, 15, 23, 30, tzinfo=timezone.utc), date(2026, 1, 16)),  # CET, +1
    (datetime(2026, 1, 15, 22, 30, tzinfo=timezone.utc), date(2026, 1, 15)),
])
def test_the_day_is_the_german_calendar_day(monkeypatch, utc, berlin):
    import shared.ki_text_failures as ki_text_failures

    class _At(datetime):
        @classmethod
        def now(cls, tz=None):
            return utc.astimezone(tz)

    monkeypatch.setattr(ki_text_failures, "datetime", _At)
    assert ki_text_failures.berlin_today() == berlin


@pytest.mark.parametrize(("error", "key"), [
    (WebsiteFetchError("HTTP 403", http_code=1001), K.campaign.ki_reason_website_unreachable),
    (WebsiteFetchError("timed out", http_code=1005), K.campaign.ki_reason_website_unreachable),
    (WebsiteFetchError("refused", http_code=1006), K.campaign.ki_reason_website_unreachable),
    (WebsiteFetchError("no text", http_code=1002), K.campaign.ki_reason_website_no_text),
    (Exception("AI_JSON_PARSE_ERROR: Firma: Expecting value"), K.campaign.ki_reason_unusable),
    (Exception("AI_EMPTY_RESPONSE: nothing"), K.campaign.ki_reason_unusable),
    (LLMError(ErrorKind.TIMEOUT), K.campaign.ki_reason_timeout),
    (LLMError(ErrorKind.REFUSED), K.campaign.ki_reason_refused),
    (LLMError(ErrorKind.TRUNCATED), K.campaign.ki_reason_unusable),
    (LLMError(ErrorKind.BAD_REQUEST, code=400), K.campaign.ki_reason_service),
    (RuntimeError("something of the SDK"), K.campaign.ki_reason_service),
])
def test_every_failure_has_its_reason(error, key):
    assert ki_text_reason(error) == key


def test_the_german_texts():
    i18n = get_i18n()
    previous = i18n.current_language
    i18n.set_language("de")
    try:
        reason = tr(K.campaign.ki_reason_website_unreachable)
        assert tr(K.campaign.ki_text_left, company="Musterbau", reason=reason, n=2) == (
            "Kein KI-Text für Musterbau (Webseite nicht erreichbar). Die Firma bleibt sendbar "
            "und wird an einem anderen Tag erneut versucht (Tag 2 von 3).")
        assert tr(K.campaign.ki_text_failed_three_days, reason=reason) == (
            "KI-Text an 3 verschiedenen Tagen fehlgeschlagen: Webseite nicht erreichbar")
        assert tr(K.campaign.ki_text_left_no_day, company="Musterbau", reason=reason) == (
            "Kein KI-Text für Musterbau (Webseite nicht erreichbar). Die Firma bleibt sendbar "
            "und wird an einem anderen Tag erneut versucht.")
        # The German wording of this message is provisional.
        assert tr(K.campaign.ki_text_skipped_three_days, company="Musterbau",
                  reason=reason) == ("⏭️ Musterbau übersprungen: KI-Text an 3 verschiedenen "
                                     "Tagen fehlgeschlagen (Webseite nicht erreichbar)")
        assert tr(K.campaign.completed_with_ai_left, left=2) == (
            "Kampagne abgeschlossen. 2 Firma(en) ohne KI-Text zurückgestellt; sie bleiben "
            "reserviert und werden über „Neu planen“ im Tab „Geplant“ an einem anderen Tag "
            "erneut versucht.")
        assert tr(K.campaign.ai_left_text, id=7, left=2) == (
            "Kampagne #7: Für 2 Firma(en) konnte heute kein KI-Text erstellt werden, deshalb "
            "haben sie nichts bekommen. Sie sind nicht als fehlgeschlagen vermerkt und bleiben "
            "für diese Kampagne reserviert. Im Tab „Geplant“ mit „Neu planen“ an einem anderen "
            "Tag erneut versuchen; nach drei Tagen ohne KI-Text wird eine Firma als "
            "fehlgeschlagen vermerkt.")
        assert [tr(key) for key in (
            K.campaign.ki_reason_website_unreachable, K.campaign.ki_reason_website_no_text,
            K.campaign.ki_reason_service, K.campaign.ki_reason_timeout,
            K.campaign.ki_reason_refused, K.campaign.ki_reason_unusable)] == [
            "Webseite nicht erreichbar", "Webseite ohne Text", "KI-Dienst gestört",
            "Zeitüberschreitung", "KI hat abgelehnt", "Antwort unbrauchbar"]
        assert KI_TEXT_DAYS == 3
    finally:
        i18n.set_language(previous)


# --------------------------------------------------------------------------- #
# Scheduled campaigns on PostgreSQL, with Reschedule in between
# --------------------------------------------------------------------------- #

class _Clock:
    """The day of the three-days rule, set by each test."""

    day = DAY_1


def _ki_run(app_: SimpleNamespace, window: object, campaign_id: int,
            fail_for: set[str]) -> tuple[object, list[str]]:
    """Run the due campaign with letter text; the firms in *fail_for* are blocked.

    Returns:
        The worker and the status lines it showed.
    """
    worker = live._due(app_, window, campaign_id)
    worker.ai_enabled = True
    worker._ai_templates = {"email_1": "{ki_url_text}"}
    worker._collect_urls = lambda company: [f"https://{company['email'].split('@')[0]}.example"]
    worker._today = lambda: _Clock.day

    def generate(urls: list[str], name: str, **_kwargs: object) -> str:
        if name in fail_for:
            raise WebsiteFetchError(f"HTTP 403 {urls[0]}", http_code=1001)
        return "Ein Absatz."

    worker.gemini_service = SimpleNamespace(generate_personalization=generate)
    status: list[str] = []
    worker.status_changed.connect(status.append)
    worker.run()
    return worker, status


def _statuses(window: object, campaign_id: int) -> dict[int, tuple[str, str | None]]:
    return {row["company_id"]: (row["status"], row["error_message"])
            for row in window.scheduled_ctrl.get_companies(campaign_id)}


def _reschedule(window: object, campaign_id: int) -> int:
    window._on_reschedule(campaign_id)
    return window.scheduled_ctrl.get_all(["pending"])[0]["id"]


def _email_rows(app_: SimpleNamespace, db: object) -> list[tuple]:
    from database.profile_tables import table_name

    table = table_name("emails_sent", app_.profiles.get_profile_id(live.PROFILES[0]))
    return query(db, f"SELECT company_id, status, error_message FROM {table} ORDER BY company_id")


def test_a_firm_without_text_stays_reserved_and_reschedule_carries_it_to_day_three(
    app, pg_core_db, monkeypatch
):
    window, campaign_id, shown = live._scheduled_campaign(app, pg_core_db, monkeypatch)
    _Clock.day = DAY_1
    _worker, status = _ki_run(app, window, campaign_id, {"Kunde 1"})
    assert app.outbox == ["kunde2@customer.example", "kunde3@customer.example"]
    assert _statuses(window, campaign_id)[1] == ("reserved", None)
    assert [row[0] for row in _email_rows(app, pg_core_db)] == [2, 3]
    assert shown == [tr(K.campaign.ai_left_text, id=campaign_id, left=1)]
    assert tr(K.campaign.completed_with_ai_left, left=1) in status

    _Clock.day = DAY_2
    again = _reschedule(window, campaign_id)
    assert list(_statuses(window, again)) == [1]
    _ki_run(app, window, again, {"Kunde 1"})
    assert _statuses(window, again)[1] == ("reserved", None)
    assert query(pg_core_db, "SELECT day FROM ki_text_failures ORDER BY day") == [
        (DAY_1,), (DAY_2,)]

    _Clock.day = DAY_3
    third = _reschedule(window, again)
    _ki_run(app, window, third, {"Kunde 1"})
    filed = tr(K.campaign.ki_text_failed_three_days,
               reason=tr(K.campaign.ki_reason_website_unreachable))
    assert _statuses(window, third)[1] == ("failed", filed)
    assert _email_rows(app, pg_core_db)[0] == (1, "failed", filed)
    assert app.outbox == ["kunde2@customer.example", "kunde3@customer.example"]


def test_a_text_on_the_third_day_mails_the_firm_and_forgets_its_days(
    app, pg_core_db, monkeypatch
):
    window, campaign_id, _shown = live._scheduled_campaign(app, pg_core_db, monkeypatch)
    for day in (DAY_1, DAY_2):
        _Clock.day = day
        _ki_run(app, window, campaign_id, {"Kunde 1"})
        campaign_id = _reschedule(window, campaign_id)
    assert len(query(pg_core_db, "SELECT 1 FROM ki_text_failures")) == 2
    app.outbox.clear()
    _Clock.day = DAY_3
    _ki_run(app, window, campaign_id, set())
    assert app.outbox == ["kunde1@customer.example"]
    assert _statuses(window, campaign_id)[1][0] == "sent"
    assert query(pg_core_db, "SELECT 1 FROM ki_text_failures") == []

