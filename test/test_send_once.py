#!/usr/bin/env python3
"""Tests for the send-once guarantee: bookkeeping may never re-send a message.

A campaign email is composed once, delivered with bounded retries, and only
then recorded. The regression this pins down: recording used to live inside
the delivery retry loop, so a database fault after a successful SMTP handoff
looked like a delivery failure and the recipient got up to three copies.

Covers:
  1. Delivery retries  — which SMTP errors are worth another attempt
  2. Send-once         — a failing DB write costs the record, never a copy
  3. record_delivery   — retry, reconnect, and the journal of last resort

Run:
    python -m pytest test/test_send_once.py -v
"""

import json
import logging
import os
import smtplib
import sys
from datetime import date
from email.message import EmailMessage
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest  # noqa: E402

from shared.delivery_outcome import DeliveryUnknownError  # noqa: E402
from workers.email_worker import EmailWorker, OutgoingEmail, is_transient_send_error  # noqa: E402
from workers.worker_base import UNRECORDED_SENDS_LOG, WorkerBase  # noqa: E402


# ============================================================================
# Delivery-error classification
# ============================================================================


@pytest.mark.parametrize(
    "exc",
    [
        smtplib.SMTPServerDisconnected("connection lost"),
        smtplib.SMTPConnectError(421, b"try later"),
        smtplib.SMTPHeloError(421, b"try later"),
        smtplib.SMTPDataError(451, b"temporary local problem"),
        ConnectionResetError("peer reset"),
        TimeoutError("timed out"),
    ],
)
def test_transient_delivery_errors_are_retried(exc):
    assert is_transient_send_error(exc) is True


@pytest.mark.parametrize(
    "exc",
    [
        smtplib.SMTPRecipientsRefused({"x@y.de": (550, b"no such user")}),
        smtplib.SMTPSenderRefused(550, b"sender rejected", "from@x.de"),
        smtplib.SMTPDataError(552, b"message too large"),
        smtplib.SMTPNotSupportedError("no STARTTLS"),
    ],
)
def test_permanent_delivery_errors_are_not_retried(exc):
    assert is_transient_send_error(exc) is False


# ============================================================================
# Send-once — the regression
# ============================================================================


def _composed() -> EmailMessage:
    """A composed mail, as compose_email() hands it over."""
    msg = EmailMessage()
    msg["Message-ID"], msg["To"] = "<abc@x.de>", "info@musterried.example"
    return msg


class _RecordingWorker:
    """EmailWorker with just enough state to drive _send_with_retries."""

    def __init__(self, smtp_error=None):
        self.smtp_config = {"smtp_host": "mail.example.de"}
        self._running = True
        self.status_changed = SimpleNamespace(emit=lambda *a: None)
        self.paused = False
        self.slept = []
        self._outgoing = OutgoingEmail(
            msg=_composed(),
            recipient_email="info@musterried.example",
            recipient_name="Musterried GmbH",
            pdf_count=0,
            letter1_str="01.01.2026",
            letter2_str="15.01.2026",
        )

    # Stand-ins for the real methods
    def compose_email(self, company):
        return self._outgoing

    def _profile_problem(self):
        return ""

    def pause(self):
        self.paused = True

    _pause_for_the_account = EmailWorker._pause_for_the_account
    _hand_over = EmailWorker._hand_over
    _out_of_attempts = EmailWorker._out_of_attempts

    def sleep_interruptible(self, seconds):
        self.slept.append(seconds)


def _run_send(monkeypatch, deliveries):
    """Drive _send_with_retries with *deliveries* as the per-attempt outcomes.

    Each entry is either None (accepted) or an exception to raise.
    """
    handed_over = []

    def fake_smtp_send(smtp_config, msg):
        outcome = deliveries[len(handed_over)]
        handed_over.append(msg)
        if outcome is not None:
            raise outcome

    # Patched on the dispatcher, not on EmailWorker: all three send workers
    # go through it, and it is what picks SMTP or Amazon SES.
    monkeypatch.setattr("shared.mail_sender.send", fake_smtp_send)
    worker = _RecordingWorker()
    delivered, outgoing, error = EmailWorker._send_with_retries(worker, {"firma": "X"})
    return SimpleNamespace(
        delivered=delivered, outgoing=outgoing, error=error,
        handed_over=handed_over, worker=worker,
    )


def test_the_provider_message_id_is_kept_for_the_record(monkeypatch):
    """What the transport returns has to survive as far as _record_sent.

    Amazon SES replaces the Message-ID header with its own value and keys every
    bounce and complaint event on that, so a send whose provider id was dropped
    can never be matched to the report that it bounced.
    """
    monkeypatch.setattr("shared.mail_sender.send", lambda c, m: "0100019deadbeef")
    worker = _RecordingWorker()
    delivered, outgoing, _ = EmailWorker._send_with_retries(worker, {"firma": "X"})

    assert delivered is True
    assert outgoing.provider_message_id == "0100019deadbeef"


def test_the_smtp_path_leaves_the_provider_id_unset(monkeypatch):
    """Over SMTP our own Message-ID is what reached the recipient, so there is
    nothing to reconcile and the column stays NULL."""
    monkeypatch.setattr("shared.mail_sender.send", lambda c, m: None)
    worker = _RecordingWorker()
    _, outgoing, _ = EmailWorker._send_with_retries(worker, {"firma": "X"})

    assert outgoing.provider_message_id is None


def test_database_failure_after_delivery_does_not_resend(monkeypatch, tmp_path):
    """The regression: recording is outside the retry loop, so one copy only."""
    monkeypatch.setattr("shared.paths.get_app_data_dir", lambda: tmp_path)
    result = _run_send(monkeypatch, [None])
    assert result.delivered is True
    assert len(result.handed_over) == 1

    class BrokenDB:
        attempts = 0

        @property
        def sending(self):
            """This fake also plays the ``db.sending`` repository."""
            return self

        def mark_email_sent(self, **kwargs):
            type(self).attempts += 1
            raise Exception("current transaction is aborted")

        def is_connected(self):
            return True

    worker = SimpleNamespace(
        db=BrokenDB(), profile_name="uuid-1", test_mode=False,
        log_sent_email=lambda *a: None,
    )
    EmailWorker._record_sent(worker, {"company_id": 1}, result.outgoing)

    # Still exactly one delivery — the DB fault never reached the send path.
    assert len(result.handed_over) == 1
    assert BrokenDB.attempts == 2   # one retry, then journalled


def test_a_delivered_mail_without_its_outgoing_copy_is_still_recorded(
    make_config, monkeypatch, caplog, tmp_path
):
    """Delivered, but the OutgoingEmail is missing: the send is still recorded.

    run() used to assert the copy was there, after the delivery and before the
    record. Had it fired, the mail was out and its row missing, and the next
    campaign would mail the firm again.
    """
    monkeypatch.setattr(WorkerBase, "open_dedicated_db", staticmethod(lambda db: (db, None)))
    # No profile and no app-data directory is read or created.
    monkeypatch.setattr(EmailWorker, "_load_profile_data", lambda _self: {})
    monkeypatch.setattr("workers.email_worker.get_app_data_dir", lambda: tmp_path)
    rows = []
    sending = SimpleNamespace(mark_email_sent=lambda **row: rows.append(row),
                              clear_ki_text_failures=lambda *_: None)
    company = {"company_id": 7, "firma": "Muster GmbH", "email": "info@firma.example"}
    worker = EmailWorker(
        companies=[company], config=make_config({}), gemini_config={}, smtp_config={},
        campaign_settings={"delay_between_emails": 0, "pdf_count": 1},
        campaign_dates={"letter_1_date": date(2026, 11, 2), "letter_2_date": date(2026, 11, 16)},
        db_manager=SimpleNamespace(sending=sending), pdf_dir="", test_mode=False,
        test_email="")
    worker.ai_enabled = False
    worker._smtp_preflight = lambda: None
    worker._skip_dead_domain = lambda _company: False
    worker._profile_problem = lambda: ""
    worker._deliver = lambda _company: (True, None, "")
    logged = []
    worker.log_sent_email = lambda _company, email_addr, status: logged.append(status)

    with caplog.at_level(logging.ERROR, logger="workers.email_worker"):
        worker.run()

    assert [(row["company_id"], row["recipient_email"], row["status"]) for row in rows] == [
        (7, "info@firma.example", "sent_1")]
    assert (rows[0]["letter_date_1"], rows[0]["pdf_count"]) == ("02.11.2026", 1)
    assert rows[0]["smtp_message_id"] is None
    assert logged == ["SUCCESS"]
    assert "Delivered to Muster GmbH (ID: 7) without its outgoing message" in caplog.text


def test_transient_error_retries_up_to_three_deliveries(monkeypatch):
    dropped = smtplib.SMTPServerDisconnected("lost")
    result = _run_send(monkeypatch, [dropped, dropped, None])

    assert result.delivered is True
    assert len(result.handed_over) == 3
    assert result.worker.slept == [30, 60]


def test_stop_during_the_wait_ends_the_retries(monkeypatch):
    """Stop only cut the wait short: the mail went out at once."""
    monkeypatch.setattr(_RecordingWorker, "sleep_interruptible",
                        lambda self, _seconds: setattr(self, "_running", False))
    result = _run_send(monkeypatch, [smtplib.SMTPServerDisconnected("lost"), None])

    assert len(result.handed_over) == 1
    assert (result.delivered, result.error) == (False, None)


def test_retries_hand_over_the_same_message(monkeypatch):
    """A retry must not recompose — same Message-ID gives the server a chance to dedup."""
    result = _run_send(monkeypatch, [smtplib.SMTPServerDisconnected("lost"), None])

    assert [m["Message-ID"] for m in result.handed_over] == ["<abc@x.de>"] * 2


def test_permanent_rejection_is_attempted_once(monkeypatch):
    refused = smtplib.SMTPRecipientsRefused({"info@musterried.example": (550, b"unknown")})
    result = _run_send(monkeypatch, [refused])

    assert result.delivered is False
    assert len(result.handed_over) == 1
    assert result.worker.slept == []


def test_an_unknown_outcome_is_never_sent_again(monkeypatch):
    result = _run_send(monkeypatch, [DeliveryUnknownError("read timeout"), None])

    assert len(result.handed_over) == 1
    assert (result.delivered, result.error) == (False, "[may have arrived] read timeout")


def test_authentication_failure_pauses_the_campaign(monkeypatch):
    result = _run_send(monkeypatch, [smtplib.SMTPAuthenticationError(535, b"bad login")])

    assert result.delivered is False
    assert len(result.handed_over) == 1
    assert result.worker.paused is True
    assert result.error is None  # no failed row: the firm is mailed after Resume


def test_composition_failure_never_reaches_smtp(monkeypatch):
    handed_over = []
    monkeypatch.setattr(
        "shared.mail_sender.send", lambda c, m: handed_over.append(m)
    )
    worker = _RecordingWorker()
    worker.compose_email = lambda company: (_ for _ in ()).throw(ValueError("no email"))

    delivered, outgoing, error = EmailWorker._send_with_retries(worker, {"firma": "X"})

    assert delivered is False
    assert outgoing is None
    assert "no email" in error
    assert handed_over == []


# ============================================================================
# WorkerBase.record_delivery
# ============================================================================


class _FlakyDB:
    """Fails *failures* times, then succeeds. Reports the connection dead once."""

    def __init__(self, failures: int, alive: bool = True):
        self.failures = failures
        self.calls = 0
        self.alive = alive
        self.reconnects = 0

    def write(self):
        self.calls += 1
        if self.calls <= self.failures:
            raise Exception("server closed the connection unexpectedly")

    def is_connected(self):
        return self.alive

    def connect(self, quiet=False):
        self.reconnects += 1
        self.alive = True


def test_record_delivery_succeeds_on_retry():
    db = _FlakyDB(failures=1)
    assert WorkerBase.record_delivery(db, db.write, {"company_id": 1}) is True
    assert db.calls == 2


def test_record_delivery_reconnects_a_dead_connection():
    db = _FlakyDB(failures=1, alive=False)
    assert WorkerBase.record_delivery(db, db.write, {"company_id": 1}) is True
    assert db.reconnects == 1


def test_record_delivery_journals_what_it_cannot_write(tmp_path, monkeypatch):
    monkeypatch.setattr("shared.paths.get_app_data_dir", lambda: tmp_path)
    db = _FlakyDB(failures=99)

    recorded = WorkerBase.record_delivery(
        db, db.write, {"company_id": 7, "recipient_email": "info@musterried.example"}
    )

    assert recorded is False
    entry = json.loads(
        (tmp_path / "logs" / UNRECORDED_SENDS_LOG).read_text(encoding="utf-8").strip()
    )
    assert entry["company_id"] == 7
    assert entry["recipient_email"] == "info@musterried.example"
    assert "closed the connection" in entry["error"]


def test_record_delivery_reconnects_only_between_tries(tmp_path, monkeypatch):
    """After the last failed try nothing is left to retry, so no reconnect."""
    monkeypatch.setattr("shared.paths.get_app_data_dir", lambda: tmp_path)
    db = _FlakyDB(failures=99, alive=False)
    db.reconnected_before_try = []
    write = db.write

    def counted_write():
        db.reconnected_before_try.append(db.reconnects)
        db.alive = False
        write()

    assert WorkerBase.record_delivery(db, counted_write, {"company_id": 1}) is False
    assert db.reconnected_before_try == [0, 1]
    assert db.reconnects == 1


def _journal_lines(root) -> list[dict]:
    text = (root / "logs" / UNRECORDED_SENDS_LOG).read_text(encoding="utf-8")
    return [json.loads(line) for line in text.splitlines()]


def test_the_journal_is_created_under_a_new_data_folder(tmp_path, monkeypatch):
    root = tmp_path / "new" / "data"
    monkeypatch.setattr("shared.paths.get_app_data_dir", lambda: root)
    WorkerBase._journal_unrecorded({"company_id": 3}, None)
    assert [line["company_id"] for line in _journal_lines(root)] == [3]


def test_the_journal_keeps_every_entry(tmp_path, monkeypatch):
    monkeypatch.setattr("shared.paths.get_app_data_dir", lambda: tmp_path)
    WorkerBase._journal_unrecorded({"company_id": 1}, OSError("gone"))
    WorkerBase._journal_unrecorded({"company_id": 2}, OSError("gone"))
    assert [line["company_id"] for line in _journal_lines(tmp_path)] == [1, 2]


def test_a_journal_entry_is_readable_utf8_with_its_time(tmp_path, monkeypatch):
    monkeypatch.setattr("shared.paths.get_app_data_dir", lambda: tmp_path)
    WorkerBase._journal_unrecorded(
        {"company_id": 4, "recipient_name": "Bäckerei Müller", "at": date(2026, 12, 1)}, None
    )
    raw = (tmp_path / "logs" / UNRECORDED_SENDS_LOG).read_text(encoding="utf-8")
    assert "Bäckerei Müller" in raw
    entry = json.loads(raw)
    assert entry["at"] == "2026-12-01"
    assert entry["error"] is None
    assert entry["logged_at"][:4].isdigit()


# ============================================================================
# A DB fault while recording a failure must not also lose the failure signal
#
# ``_save_failed`` had ``email_failed.emit(...)`` INSIDE the try that writes
# the row. A dropped connection is ordinary in a campaign that idles two
# minutes between sends, and after one every later failure vanished from the
# Active tab's counter and its failed-items table - while finished_stats still
# counted them, so the run ended claiming failures the UI never showed.
# ============================================================================


def test_the_failure_signal_survives_a_dead_database():
    worker = EmailWorker.__new__(EmailWorker)
    worker.test_mode = False
    worker.test_email = ""
    worker.profile_name = "p"
    worker.db = SimpleNamespace(sending=SimpleNamespace(
        mark_email_sent=lambda **kw: (_ for _ in ()).throw(OSError("connection closed"))
    ))
    seen = []
    worker.email_failed = SimpleNamespace(emit=lambda c, m: seen.append((c, m)))

    worker._save_failed({"company_id": 1, "firma": "Muster GmbH",
                         "email": "x@muster.de"}, "SMTP 550")

    assert seen == [({"company_id": 1, "firma": "Muster GmbH",
                      "email": "x@muster.de"}, "SMTP 550")]


def test_the_record_of_an_unknown_outcome_is_not_lost():
    """Without its row the next campaign would mail the firm again."""
    db = _FlakyDB(failures=1, alive=False)
    db.sending = SimpleNamespace(mark_email_sent=lambda **kw: db.write())
    worker = SimpleNamespace(db=db, test_mode=False, profile_name="p",
                             email_failed=SimpleNamespace(emit=lambda *a: None))
    EmailWorker._save_failed(worker, {"company_id": 1, "email": "x@muster.de"},
                             str(DeliveryUnknownError("read timeout")))

    assert (db.calls, db.reconnects) == (2, 1)


def test_the_failure_signal_still_fires_when_the_database_is_fine():
    worker = EmailWorker.__new__(EmailWorker)
    worker.test_mode = False
    worker.test_email = ""
    worker.profile_name = "p"
    written = []
    worker.db = SimpleNamespace(sending=SimpleNamespace(mark_email_sent=lambda **kw: written.append(kw)))
    seen = []
    worker.email_failed = SimpleNamespace(emit=lambda c, m: seen.append(m))

    worker._save_failed({"company_id": 7, "firma": "X", "email": "a@b.de"}, "boom")

    assert written and written[0]["status"] == "failed"
    assert seen == ["boom"]
