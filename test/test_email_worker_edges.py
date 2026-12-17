"""Edges of the campaign's send path that mutation testing found unchecked.

See docs/mutation_2026-12.md. The worker runs synchronously on the test
thread; delivery, AI text, the dead-domain check and the waits are
stand-ins, so nothing is sent and no profile or app-data folder is read.
Every company and address is synthetic (``.example``).
"""

from __future__ import annotations

import json
import smtplib
import threading
from datetime import date
from email.mime.multipart import MIMEMultipart
from types import SimpleNamespace

import pytest

from shared.delivery_outcome import DeliveryUnknownError
from shared.lead_mode import LEAD_MODE_EMAIL_ONLY
from shared.smtp_sender import bcc_copy_target
from workers import email_worker
from workers.email_worker import LEFT_SENDABLE, EmailWorker, OutgoingEmail, is_transient_send_error
from workers.worker_base import UNRECORDED_SENDS_LOG, WorkerBase

TEST_ADDRESS = "test@sender.example"


def _company(company_id: int) -> dict:
    return {"company_id": company_id, "firma": f"Firma {company_id}",
            "email": f"info@firma{company_id}.example"}


def _outgoing(message_id: str = "<m1@sender.example>") -> OutgoingEmail:
    msg = MIMEMultipart()
    msg["Message-ID"] = message_id
    return OutgoingEmail(msg=msg, recipient_email="info@firma1.example",
                         recipient_name="Firma 1", pdf_count=2,
                         letter1_str="02.11.2026", letter2_str="16.11.2026",
                         provider_message_id="ses-1")


# ============================================================================
# Retry verdicts
# ============================================================================


@pytest.mark.parametrize("exc, transient", [
    (smtplib.SMTPRecipientsRefused({"a@x.example": (400, b"later")}), True),
    (smtplib.SMTPRecipientsRefused({"a@x.example": (500, b"no")}), False),
    (smtplib.SMTPResponseException(400, b"later"), True),
    (smtplib.SMTPResponseException(500, b"no"), False),
], ids=["rcpt 400", "rcpt 500", "reply 400", "reply 500"])
def test_4xx_is_worth_another_try_and_5xx_is_not(exc, transient):
    assert is_transient_send_error(exc) is transient


# ============================================================================
# One firm: failed rows, dead domains, the preflight
# ============================================================================


def _bare_worker(**attrs) -> EmailWorker:
    """An EmailWorker without __init__: no profile, no Qt signals connected."""
    worker = EmailWorker.__new__(EmailWorker)
    rows: list = []
    worker.rows = rows
    worker.test_mode = False
    worker.test_email = TEST_ADDRESS
    worker.profile_name = "p1"
    worker.db = SimpleNamespace(sending=SimpleNamespace(mark_email_sent=lambda **r: rows.append(r)))
    worker.email_failed = SimpleNamespace(emit=lambda *a: None)
    worker.status_changed = SimpleNamespace(emit=lambda *a: None)
    for name, value in attrs.items():
        setattr(worker, name, value)
    return worker


@pytest.mark.parametrize("test_mode, recipient", [(False, "info@firma1.example"),
                                                  (True, TEST_ADDRESS)])
def test_a_failed_row_names_who_the_mail_was_for(test_mode, recipient):
    worker = _bare_worker(test_mode=test_mode)
    assert worker._save_failed(_company(1), "x" * 600) is True
    assert worker.rows == [{
        "company_id": 1, "recipient_email": recipient, "recipient_name": "Firma 1",
        "status": "failed", "error_message": "x" * 500, "profile_name": "p1",
    }]


def test_a_failed_row_without_a_name_says_unknown():
    worker = _bare_worker()
    worker._save_failed({"company_id": 1, "email": "info@firma1.example"}, "550")
    assert worker.rows[0]["recipient_name"] == "Unknown"


def test_a_failed_row_that_could_not_be_written_says_so():
    def broken(**row):
        raise OSError("connection closed")

    worker = _bare_worker()
    worker.db = SimpleNamespace(sending=SimpleNamespace(mark_email_sent=broken))
    assert worker._save_failed(_company(1), "550") is False


def test_a_mail_that_may_have_arrived_is_recorded_through_the_journal_path(tmp_path,
                                                                          monkeypatch):
    monkeypatch.setattr("shared.paths.get_app_data_dir", lambda: tmp_path)

    def broken(**row):
        raise OSError("connection closed")

    worker = _bare_worker()
    worker.db = SimpleNamespace(sending=SimpleNamespace(mark_email_sent=broken),
                                is_connected=lambda: True)
    outcome = str(DeliveryUnknownError("connection dropped after DATA"))
    assert worker._save_failed(_company(4), outcome) is False
    journal = json.loads((tmp_path / "logs" / UNRECORDED_SENDS_LOG).read_text(encoding="utf-8"))
    assert {k: v for k, v in journal.items() if k not in ("logged_at", "error")} == {
        "channel": "email", "company_id": 4, "recipient_email": "info@firma4.example",
        "profile_name": "p1", "outcome": outcome,
    }


def test_a_firm_whose_domain_takes_no_mail_is_filed_failed(monkeypatch):
    asked: list = []
    monkeypatch.setattr(email_worker.mail_domain, "domain_accepts_mail",
                        lambda address: asked.append(address) or False)
    saved: list = []
    worker = _bare_worker(failed_count=1, _stats_lock=threading.Lock())
    worker._save_failed = lambda company, reason: saved.append(company)
    assert worker._skip_dead_domain(_company(1)) is True
    assert asked == ["info@firma1.example"]
    assert worker.failed_count == 2
    assert saved == [_company(1)]


@pytest.mark.parametrize("test_mode, probe", [(False, None), (True, TEST_ADDRESS)])
def test_the_preflight_probes_the_test_address_only_in_test_mode(monkeypatch, test_mode, probe):
    probes: list = []
    monkeypatch.setattr(email_worker.mail_sender, "verify",
                        lambda config, recipient: probes.append(recipient))
    worker = _bare_worker(test_mode=test_mode, smtp_config={})
    assert worker._smtp_preflight() is None
    assert probes == [probe]


# ============================================================================
# Delivering one composed mail
# ============================================================================


def test_stop_during_an_account_pause_returns_what_was_known():
    worker = _bare_worker(_running=True, stopped_because="")
    worker._send_with_retries = lambda company: (False, None, None)
    worker._resume_event = SimpleNamespace(wait=lambda: setattr(worker, "_running", False))
    assert worker._deliver(_company(1)) == (False, None, None)


def test_a_mail_that_cannot_be_built_for_one_firm_does_not_stop_the_run():
    worker = _bare_worker(stopped_because="")
    worker.compose_email = lambda company: (_ for _ in ()).throw(ValueError("no address"))
    worker._profile_problem = lambda: ""
    assert worker._send_with_retries(_company(1)) == (False, None, "no address")
    assert worker.stopped_because == ""


def _hand_over_worker(monkeypatch, raises) -> tuple[EmailWorker, list, list]:
    stops: list = []
    paused: list = []

    def send_with_backoff(config, msg, is_stopped):
        stops.append(is_stopped)
        if raises is not None:
            raise raises
        return "ses-1"

    monkeypatch.setattr(email_worker.mail_sender, "send_with_backoff", send_with_backoff)
    worker = _bare_worker(_running=True, smtp_config={})
    worker._pause_for_the_account = paused.append
    worker.sleep_interruptible = lambda seconds: None
    return worker, stops, paused


def test_the_send_is_told_when_the_run_stops(monkeypatch):
    worker, stops, _paused = _hand_over_worker(monkeypatch, None)
    assert worker._hand_over("Firma 1", _outgoing()) == (True, "")
    assert stops[0]() is False
    worker._running = False
    assert stops[0]() is True


def test_a_server_without_tls_pauses_the_run_and_nothing_went_out(monkeypatch):
    exc = smtplib.SMTPNotSupportedError("STARTTLS extension not supported by server.")
    worker, _stops, paused = _hand_over_worker(monkeypatch, exc)
    assert worker._hand_over("Firma 1", _outgoing()) == (False, None)
    assert paused == [exc]


def test_a_permanent_refusal_keeps_its_reason(monkeypatch):
    exc = smtplib.SMTPRecipientsRefused({"info@firma1.example": (550, b"unknown user")})
    worker, _stops, _paused = _hand_over_worker(monkeypatch, exc)
    assert worker._hand_over("Firma 1", _outgoing()) == (False, repr(exc))


def test_stop_during_a_retry_wait_delivers_nothing(monkeypatch):
    worker, _stops, _paused = _hand_over_worker(monkeypatch,
                                                smtplib.SMTPServerDisconnected("gone"))
    worker._running = False
    assert worker._hand_over("Firma 1", _outgoing()) == (False, None)


def test_out_of_attempts_on_a_dead_server_pauses_and_delivered_nothing():
    paused: list = []
    worker = _bare_worker()
    worker._pause_for_the_account = paused.append
    exc = smtplib.SMTPServerDisconnected("gone")
    assert worker._out_of_attempts("Firma 1", exc) == (False, None)
    assert paused == [exc]


# ============================================================================
# Recording a delivered mail
# ============================================================================


@pytest.mark.parametrize("test_mode, status", [(False, "SUCCESS"), (True, "TEST_SUCCESS")])
def test_a_delivered_mail_is_recorded_with_every_field(test_mode, status):
    logged: list = []
    worker = _bare_worker(test_mode=test_mode)
    worker.log_sent_email = lambda company, address, kind: logged.append((address, kind))
    company = {**_company(1), "ki_url_text": "Ein Absatz."}
    worker._record_sent(company, _outgoing())
    assert worker.rows == [{
        "company_id": 1, "recipient_email": "info@firma1.example", "recipient_name": "Firma 1",
        "status": "sent_1", "smtp_message_id": "<m1@sender.example>",
        "letter_date_1": "02.11.2026", "letter_date_2": "16.11.2026",
        "ki_text": "Ein Absatz.", "pdf_count": 2, "profile_name": "p1",
        "provider_message_id": "ses-1",
    }]
    assert logged == [("info@firma1.example", status)]


def test_an_unwritable_record_is_journalled_with_its_firm(tmp_path, monkeypatch):
    monkeypatch.setattr("shared.paths.get_app_data_dir", lambda: tmp_path)

    def broken(**row):
        raise OSError("connection closed")

    worker = _bare_worker()
    worker.db = SimpleNamespace(sending=SimpleNamespace(mark_email_sent=broken),
                                is_connected=lambda: True)
    worker.log_sent_email = lambda *a: None
    worker._record_sent(_company(3), _outgoing())
    journal = json.loads((tmp_path / "logs" / UNRECORDED_SENDS_LOG).read_text(encoding="utf-8"))
    assert {k: v for k, v in journal.items() if k not in ("logged_at", "error")} == {
        "channel": "email", "company_id": 3, "recipient_email": "info@firma1.example",
        "smtp_message_id": "<m1@sender.example>", "provider_message_id": "ses-1",
        "profile_name": "p1",
    }


@pytest.mark.parametrize("test_mode, recipient", [(False, "info@firma1.example"),
                                                  (True, TEST_ADDRESS)])
def test_the_stand_in_record_names_the_real_recipient(test_mode, recipient):
    worker = _bare_worker(test_mode=test_mode)
    worker._get_letter_date_strings = lambda: ("02.11.2026", "16.11.2026")
    worker._pdf_count = lambda: 2
    stand_in = worker._outgoing_stand_in(_company(1))
    assert (stand_in.recipient_email, stand_in.recipient_name, stand_in.letter2_str) == (
        recipient, "Firma 1", "16.11.2026")


def test_the_stand_in_record_of_a_firm_without_a_name_is_empty():
    worker = _bare_worker()
    worker._get_letter_date_strings = lambda: ("", "")
    worker._pdf_count = lambda: 0
    assert worker._outgoing_stand_in({"company_id": 1}).recipient_name == ""


# ============================================================================
# The run
# ============================================================================


class _Run:
    """A campaign of *firms* firms whose every step is a recording stand-in."""

    def __init__(self, make_config, monkeypatch, tmp_path, firms=2, settings=None, **attrs):
        monkeypatch.setattr(WorkerBase, "open_dedicated_db", staticmethod(lambda db: (db, None)))
        monkeypatch.setattr(EmailWorker, "_load_profile_data", lambda _self: {})
        monkeypatch.setattr(email_worker, "get_app_data_dir", lambda: tmp_path)
        self.companies = [_company(i) for i in range(1, firms + 1)]
        self.shared_db = SimpleNamespace(sending=SimpleNamespace())
        worker = EmailWorker(
            companies=self.companies, config=make_config({}), gemini_config={},
            smtp_config={}, campaign_settings={"delay_between_emails": 0} if settings is None
            else settings,
            campaign_dates={"letter_1_date": date(2026, 11, 2),
                            "letter_2_date": date(2026, 11, 16)},
            db_manager=self.shared_db, pdf_dir="", test_mode=False, test_email="")
        worker.ai_enabled = False
        self.calls: dict[str, list] = {name: [] for name in (
            "deliver", "dead", "record", "failed", "ki", "throttle", "outage", "forms",
            "progress", "stats", "delay", "sleep")}
        self.delivery = lambda company: (True, _outgoing(), "")
        worker._smtp_preflight = lambda: None
        worker._skip_dead_domain = lambda c: self.calls["dead"].append(c) or False
        worker._profile_problem = lambda: ""
        worker._deliver = self._deliver
        worker._record_sent = lambda c, o: self.calls["record"].append((c, o))
        worker._save_failed = lambda c, e: self.calls["failed"].append((c, e))
        worker._forget_ki_text_days = lambda c: None
        worker._ki_text = lambda c, n: self.calls["ki"].append(c) or "done"
        worker._pause_when_throttled = lambda *a: self.calls["throttle"].append(a)
        worker._pause_in_an_outage = lambda *a: self.calls["outage"].append(a)
        worker._launch_form_thread = lambda c: self.calls["forms"].append(c)
        worker.sleep_interruptible = lambda s: self.calls["sleep"].append(s)
        worker.log_sent_email = lambda *a: None
        worker.progress.connect(lambda i, n: self.calls["progress"].append((i, n)))
        worker.finished_stats.connect(lambda s: self.calls["stats"].append(s))
        worker.delay_started.connect(lambda s: self.calls["delay"].append(s))
        for name, value in attrs.items():
            setattr(worker, name, value)
        self.worker = worker

    def _deliver(self, company):
        self.calls["deliver"].append((company["company_id"], company.get("_bcc_copy")))
        return self.delivery(company)

    def go(self) -> dict:
        self.worker.run()
        return self.calls["stats"][-1]


@pytest.fixture
def campaign(make_config, monkeypatch, tmp_path):
    def build(**kwargs) -> _Run:
        return _Run(make_config, monkeypatch, tmp_path, **kwargs)

    return build


def _without_duration(stats: dict) -> dict:
    return {k: v for k, v in stats.items() if k != "duration"}


def test_a_full_run_reports_its_counts(campaign):
    run = campaign()
    stats = run.go()
    assert _without_duration(stats) == {
        "total": 2, "sent": 2, "failed": 0, "left": 0, "ai_left": 0,
        "ai_generated": 0, "ai_failed": 0, "ai_skipped": 0, "stopped_because": "",
    }
    assert run.calls["progress"] == [(1, 2), (2, 2)]
    assert [c for c, _o in run.calls["record"]] == run.companies


def test_a_refusing_preflight_sends_nothing_and_reports_an_error(campaign):
    run = campaign()
    run.worker._smtp_preflight = lambda: "550 sender refused"
    assert _without_duration(run.go()) == {
        "total": 2, "sent": 0, "failed": 0, "ai_generated": 0, "ai_failed": 0,
        "ai_skipped": 0, "error": True,
    }
    assert run.calls["deliver"] == []


def test_an_error_mid_run_still_reports_its_counts(campaign):
    run = campaign()
    run.delivery = lambda company: (True, _outgoing(), "") if company["company_id"] == 1 \
        else (_ for _ in ()).throw(RuntimeError("bug"))
    assert _without_duration(run.go()) == {
        "total": 2, "sent": 1, "failed": 0, "left": 0, "ai_left": 0,
        "ai_generated": 0, "ai_failed": 0, "ai_skipped": 0, "error": True,
    }


def test_no_own_connection_still_reports_the_end(campaign, monkeypatch):
    run = campaign()
    monkeypatch.setattr(WorkerBase, "open_dedicated_db",
                        staticmethod(lambda db: (_ for _ in ()).throw(RuntimeError("refused"))))
    assert run.go()["error"] is True


def test_after_the_run_the_worker_is_idle_on_the_shared_connection(campaign, monkeypatch):
    run = campaign()
    own = SimpleNamespace(sending=SimpleNamespace(), disconnect=lambda: None)
    monkeypatch.setattr(WorkerBase, "open_dedicated_db", staticmethod(lambda db: (own, own)))
    run.go()
    assert run.worker._running is False
    assert run.worker.db is run.shared_db


def test_the_default_delay_is_two_minutes_with_15_percent_jitter(campaign, monkeypatch):
    asked: list = []
    monkeypatch.setattr(email_worker, "random",
                        SimpleNamespace(randint=lambda a, b: asked.append((a, b)) or 0))
    monkeypatch.setattr(email_worker, "time", SimpleNamespace(time=lambda: 1000.0))
    run = campaign(settings={})
    run.go()
    assert asked == [(-18, 18)]
    assert run.calls["delay"] == [120]
    assert run.calls["sleep"] == [120]


def test_the_wait_is_the_delay_plus_jitter_minus_the_time_already_spent(campaign, monkeypatch):
    clock = iter([1000.0, 1010.0, 2000.0, 2010.0])
    monkeypatch.setattr(email_worker, "random", SimpleNamespace(randint=lambda a, b: 5))
    monkeypatch.setattr(email_worker, "time", SimpleNamespace(time=lambda: next(clock)))
    run = campaign(settings={"delay_between_emails": 100})
    run.go()
    assert run.calls["delay"] == [95]


@pytest.mark.parametrize("delay, waits", [(0, []), (1, [1])])
def test_a_wait_happens_only_when_there_is_time_left(campaign, monkeypatch, delay, waits):
    monkeypatch.setattr(email_worker, "random", SimpleNamespace(randint=lambda a, b: 0))
    monkeypatch.setattr(email_worker, "time", SimpleNamespace(time=lambda: 1000.0))
    run = campaign(settings={"delay_between_emails": delay})
    run.go()
    assert run.calls["delay"] == waits


@pytest.mark.parametrize("firms, waits", [(1, 0), (2, 1), (3, 2)])
def test_there_is_no_wait_after_the_last_firm(campaign, monkeypatch, firms, waits):
    monkeypatch.setattr(email_worker, "random", SimpleNamespace(randint=lambda a, b: 0))
    monkeypatch.setattr(email_worker, "time", SimpleNamespace(time=lambda: 1000.0))
    run = campaign(firms=firms, settings={"delay_between_emails": 30})
    run.go()
    assert len(run.calls["delay"]) == waits


def test_a_dead_domain_is_skipped_and_the_next_firm_mailed(campaign):
    run = campaign()
    run.worker._skip_dead_domain = lambda c: run.calls["dead"].append(c) or c["company_id"] == 1
    run.go()
    assert run.calls["dead"] == run.companies
    assert [cid for cid, _copy in run.calls["deliver"]] == [2]
    assert run.calls["progress"] == [(1, 2), (2, 2)]


def test_every_mail_of_a_small_run_carries_the_copy(campaign):
    run = campaign()
    run.go()
    assert run.calls["deliver"] == [(1, True), (2, True)]


def test_a_large_run_carries_a_sample_of_copies(campaign):
    run = campaign(firms=120)
    run.go()
    copies = [cid for cid, copy in run.calls["deliver"] if copy]
    assert copies[:10] == list(range(1, 11))
    assert len(copies) == bcc_copy_target(120)


def test_a_failed_firm_keeps_the_reason_the_server_gave(campaign):
    run = campaign()
    run.delivery = lambda company: (False, _outgoing(), "550 mailbox unknown")
    run.go()
    assert [e for _c, e in run.calls["failed"]] == ["550 mailbox unknown"] * 2


def test_the_record_is_made_from_the_delivered_mail(campaign):
    outgoing = _outgoing("<exact@sender.example>")
    run = campaign(firms=1)
    run.delivery = lambda company: (True, outgoing, "")
    run.go()
    assert run.calls["record"][0][1] is outgoing


def test_the_outage_counter_hears_what_happened(campaign):
    run = campaign(firms=1)
    run.go()
    assert run.calls["outage"] == [(True, "")]


@pytest.mark.parametrize("firms, notes", [(1, []), (2, [(False, True)])])
def test_left_sendable_is_counted_towards_a_pause_but_not_after_the_last(campaign, firms,
                                                                          notes):
    run = campaign(firms=firms)
    run.delivery = lambda company: (False, _outgoing(), LEFT_SENDABLE)
    run.go()
    assert run.calls["throttle"] == notes


@pytest.mark.parametrize("send_forms, analyzer, delivered, launched", [
    (True, True, True, True),
    (False, True, True, False),
    (True, False, True, False),
    (True, True, False, False),
], ids=["sent", "forms off", "no analyzer", "not sent"])
def test_a_contact_form_follows_only_a_delivered_mail(campaign, send_forms, analyzer,
                                                      delivered, launched):
    run = campaign(firms=1)
    run.worker.send_forms = send_forms
    run.worker._forms_analyzer = object() if analyzer else None
    run.delivery = lambda company: (delivered, _outgoing(), "" if delivered else "550")
    run.go()
    assert run.calls["forms"] == ([run.companies[0]] if launched else [])


# The AI paragraph -----------------------------------------------------------


def _ai_run(campaign, **attrs) -> _Run:
    run = campaign(firms=1)
    run.worker.ai_enabled = True
    run.worker.gemini_service = object()
    run.worker._load_ai_templates = lambda: {"email_1": "{ki_url_text}"}
    for name, value in attrs.items():
        setattr(run.worker, name, value)
    return run


def test_email_only_mode_writes_no_ai_paragraph(campaign):
    run = _ai_run(campaign, lead_mode=LEAD_MODE_EMAIL_ONLY)
    run.go()
    assert run.calls["ki"] == []
    assert run.worker.ai_enabled is False


def test_unreadable_templates_keep_the_ai_paragraph(campaign):
    run = _ai_run(campaign)
    run.worker._load_ai_templates = lambda: (_ for _ in ()).throw(OSError("locked"))
    run.go()
    assert run.calls["ki"] == run.companies


def test_templates_without_the_ai_token_need_no_ai(campaign):
    run = _ai_run(campaign)
    run.worker._load_ai_templates = lambda: {}
    run.go()
    assert run.calls["ki"] == []
    assert run.worker.ai_enabled is False


def test_ai_switched_off_is_never_asked(campaign):
    run = _ai_run(campaign, ai_enabled=False)
    run.go()
    assert run.calls["ki"] == []


# Stopping and pausing ---------------------------------------------------------


def test_a_resumed_run_mails_the_rest(campaign):
    run = campaign()
    run.worker._paused = True  # its resume event is set: the wait returns at once
    run.go()
    assert [cid for cid, _copy in run.calls["deliver"]] == [1, 2]


def _stopping(run: _Run):
    def deliver(company):
        run.worker.stop()
        return True, _outgoing(), ""

    return deliver


@pytest.mark.parametrize("scenario", [
    "stop", "stop while paused", "profile", "paused for the account", "ai stopped",
    "stop during ai",
])
def test_every_way_out_of_the_loop_still_reports_the_run(campaign, scenario):
    run = campaign()
    worker = run.worker
    if scenario == "stop":
        run.delivery = _stopping(run)
    elif scenario == "stop while paused":
        worker._paused = True
        worker._resume_event = SimpleNamespace(wait=worker.stop, set=lambda: None,
                                               clear=lambda: None)
    elif scenario == "profile":
        worker._profile_problem = lambda: "the letterhead is missing"
    elif scenario == "paused for the account":
        run.delivery = lambda company: (False, None, None)
    else:
        worker.ai_enabled, worker.gemini_service = True, object()
        worker._load_ai_templates = lambda: {"email_1": "{ki_url_text}"}
        if scenario == "ai stopped":
            worker._ki_text = lambda c, n: "stopped"
        else:
            worker._ki_text = lambda c, n: worker.stop() or "done"
    stats = run.go()
    assert stats["total"] == 2
    assert len(run.calls["deliver"]) <= 1
    if scenario == "profile":
        assert stats["stopped_because"] == "the letterhead is missing"
        assert run.calls["deliver"] == []
