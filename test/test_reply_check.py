#!/usr/bin/env python3
"""The reply check as one service: load pending -> scan -> record -> mark.

Four callers used to write this cycle by hand and had already diverged. These
tests pin the invariants that make one shared cycle safe, and most of them exist
because getting them wrong loses a reply permanently rather than noisily.

Run:
    python -m pytest test/test_reply_check.py -v
"""

import os
import sys
from datetime import date

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest  # noqa: E402

from shared.reply_mailbox import MailboxAccount, MailboxGroup  # noqa: E402
from workers.reply_check import ReplyCheck  # noqa: E402
from workers.reply_scanner import ReplyCheckError, ScanResult, ScanState  # noqa: E402

RELAY = "mailing.mailbox@portal-service.example"


def _account(user=RELAY) -> MailboxAccount:
    return MailboxAccount(host="mail.norvia.de", port=993, user=user,
                          password="pw", own=frozenset({user}), source="smtp")


def _group(*db_keys, user=RELAY) -> MailboxGroup:
    return MailboxGroup(
        account=_account(user),
        profiles=tuple(f"Firma {k}" for k in db_keys),
        db_keys=tuple(db_keys),
    )


def _row(row_id, db_key, address="kunde@firma.de") -> dict:
    return {"id": row_id, "company_id": row_id, "recipient_email": address,
            "profile_name": db_key, "smtp_message_id": f"<{row_id}@x>"}


class _DB:
    """Records what was asked and written; can be told to fail either."""

    def __init__(self, pending=None, fail_pending=False, fail_write_ids=()):
        self._pending = dict(pending or {})
        self.fail_pending = fail_pending
        self.fail_write_ids = set(fail_write_ids)
        self.asked = []
        self.written = []
        self.reasons = {}

    @property
    def sending(self):
        """This fake also plays the ``db.sending`` repository."""
        return self

    def get_pending_emails_all_profiles(self, db_keys):
        self.asked.append(list(db_keys))
        if self.fail_pending:
            raise RuntimeError("database is down")
        rows = []
        for key in db_keys:
            rows.extend(self._pending.get(key, []))
        return rows

    def update_email_status(self, row_id, status, error_message=None,
                            profile_name=None):
        if row_id in self.fail_write_ids:
            raise RuntimeError("write failed")
        self.written.append((row_id, status, profile_name))
        if error_message:
            self.reasons[row_id] = error_message
        # A recorded row is no longer pending, as in the real database.
        for key, rows in self._pending.items():
            self._pending[key] = [r for r in rows if r["id"] != row_id]


def _scanner_factory(matched=(), bounced=(), marks=None, scanned=1,
                     raises=None, built=None):
    """A stand-in scanner: no IMAP, a canned verdict."""

    class _Scanner:
        def __init__(self, account, own, **kw):
            if built is not None:
                built.append(account.user)

        def scan(self, pending):
            if raises is not None:
                raise raises
            result = ScanResult()
            result.folders = ["INBOX"]
            result.scanned = scanned
            result.matched = [r for r in pending if r["id"] in set(matched)]
            result.bounced = [
                dict(r, bounce_status="5.1.1", bounce_recipient=r["recipient_email"])
                for r in pending if r["id"] in set(bounced)
            ]
            result.folder_marks = dict(
                marks if marks is not None else {"INBOX": (1, date(2026, 9, 1), 42)}
            )
            return result

    return _Scanner


# ---------------------------------------------------------------------------
# The cycle
# ---------------------------------------------------------------------------

def test_an_account_with_nothing_pending_opens_no_connection():
    built = []
    db = _DB()
    report = ReplyCheck(db, ScanState(), _scanner_factory(built=built)).run([_group("a")])

    assert db.asked == [["a"]], "one cheap query, keyed by profile UUID"
    assert built == [], "and no socket"
    assert report.accounts == 0 and report.recorded == 0


def test_one_query_and_one_connection_serve_every_profile_of_a_mailbox():
    built = []
    db = _DB({"a": [_row(1, "a")], "b": [_row(1, "b", "andere@firma.de")]})
    ReplyCheck(db, ScanState(), _scanner_factory(matched=(1,), built=built)).run(
        [_group("a", "b")]
    )

    # Every question is asked for the WHOLE account, never per profile: the
    # load, and the cheap re-read that checks nothing was sent underneath it.
    assert db.asked == [["a", "b"], ["a", "b"]]
    assert built == [RELAY], "one connection for both profiles"


def test_the_scanner_reads_the_same_watermarks_the_service_advances():
    """They are one store or the mechanism is off, silently.

    The service advances the marks; the scanner reads them to decide what to
    skip. Building the scanner without the service's state leaves it reading a
    file nobody writes, so every pass re-reads the whole window - and nothing
    fails, it is just slow forever.
    """
    seen = {}

    class _Scanner:
        def __init__(self, account, own, state=None, **kw):
            seen["state"] = state

        def scan(self, pending):
            result = ScanResult()
            result.folders = ["INBOX"]
            result.folder_marks = {}
            return result

    state = ScanState()
    ReplyCheck(_DB({"a": [_row(1, "a")]}), state, _Scanner).run([_group("a")])

    assert seen["state"] is state


def test_each_answer_is_written_back_to_the_profile_it_came_from():
    """id is unique only WITHIN a profile: the pair decides."""
    db = _DB({"a": [_row(1, "a")], "b": [_row(1, "b", "andere@firma.de")]})
    ReplyCheck(db, ScanState(), _scanner_factory(matched=(1,))).run([_group("a", "b")])

    assert db.written == [(1, "in_process", "a"), (1, "in_process", "b")]


# ---------------------------------------------------------------------------
# When the watermark may move
# ---------------------------------------------------------------------------

def _mark_of(state, account=None):
    return state.watermark(account or _account(), "INBOX", 1, date(2026, 9, 1))


def test_a_whole_pass_advances_the_watermark():
    db = _DB({"a": [_row(1, "a")]})
    state = ScanState()
    report = ReplyCheck(db, state, _scanner_factory(matched=(1,))).run([_group("a")])

    assert report.recorded == 1 and not report.marks_withheld
    assert _mark_of(state) == 42


def test_a_failed_write_withholds_the_watermark():
    """The audit blocker: a mark over an unrecorded reply hides it for good."""
    db = _DB({"a": [_row(1, "a")]}, fail_write_ids={1})
    state = ScanState()
    report = ReplyCheck(db, state, _scanner_factory(matched=(1,))).run([_group("a")])

    assert report.recorded == 0
    assert report.marks_withheld and "could not be recorded" in report.marks_withheld[0]
    assert _mark_of(state) == 0, "the window is read again next time"


def test_a_stopped_pass_withholds_the_watermark_but_keeps_what_it_recorded():
    state = ScanState()
    stop = {"now": False}

    def is_stopped():
        return stop["now"]

    class _Scanner:
        def __init__(self, account, own, **kw):
            pass

        def scan(self, pending):
            result = ScanResult()
            result.folders = ["INBOX"]
            result.matched = list(pending)
            result.folder_marks = {"INBOX": (1, date(2026, 9, 1), 42)}
            stop["now"] = True       # the user pressed Stop during the scan
            return result

    report = ReplyCheck(_DB({"a": [_row(1, "a")]}), state, _Scanner).run(
        [_group("a")], is_stopped=is_stopped,
    )
    assert report.marks_withheld and "stopped" in report.marks_withheld[0]
    assert _mark_of(state) == 0


def test_mail_sent_underneath_the_pass_withholds_the_watermark():
    """A campaign sent while the scan read: its matcher never saw that row.

    Advancing the mark would put the new mail's UID window below the watermark
    without anything having judged it.
    """
    db = _DB({"a": [_row(1, "a")]})
    state = ScanState()

    class _Scanner:
        def __init__(self, account, own, **kw):
            pass

        def scan(self, pending):
            # EmailWorker sends one more while we are reading.
            db._pending["a"] = list(db._pending["a"]) + [_row(2, "a", "neu@firma.de")]
            result = ScanResult()
            result.folders = ["INBOX"]
            result.folder_marks = {"INBOX": (1, date(2026, 9, 1), 42)}
            return result

    report = ReplyCheck(db, state, _Scanner).run([_group("a")])

    assert report.marks_withheld and "while the pass was reading" in report.marks_withheld[0]
    assert _mark_of(state) == 0


# ---------------------------------------------------------------------------
# Failure modes: the two contracts
# ---------------------------------------------------------------------------

def test_raise_mode_stops_a_caller_that_is_about_to_send():
    db = _DB({"a": [_row(1, "a")]})
    check = ReplyCheck(db, ScanState(),
                       _scanner_factory(raises=ReplyCheckError("login failed")))

    with pytest.raises(ReplyCheckError, match="login failed"):
        check.run([_group("a")], on_error="raise")


def test_collect_mode_lets_the_other_mailboxes_finish():
    """The watch: one unreachable mailbox must not silence the rest."""
    built = []

    class _Scanner:
        def __init__(self, account, own, **kw):
            built.append(account.user)
            self.account = account

        def scan(self, pending):
            if self.account.user == RELAY:
                raise ReplyCheckError("login failed")
            result = ScanResult()
            result.folders = ["INBOX"]
            result.matched = list(pending)
            result.folder_marks = {}
            return result

    db = _DB({"a": [_row(1, "a")], "b": [_row(5, "b")]})
    report = ReplyCheck(db, ScanState(), _Scanner).run(
        [_group("a"), _group("b", user="postfach@mxmuster.de")], on_error="collect",
    )

    assert len(built) == 2, "the second mailbox was still opened"
    assert report.errors and "login failed" in report.errors[0]
    assert db.written == [(5, "in_process", "b")]


def test_a_failed_pending_query_is_never_read_as_nothing_pending():
    """"Nobody answered" and "nobody could look" must not look alike."""
    db = _DB(fail_pending=True)
    report = ReplyCheck(db, ScanState(), _scanner_factory()).run([_group("a")])
    assert report.errors and "could not be loaded" in report.errors[0]

    with pytest.raises(ReplyCheckError):
        ReplyCheck(_DB(fail_pending=True), ScanState(), _scanner_factory()).run(
            [_group("a")], on_error="raise",
        )


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-v"]))


# ---------------------------------------------------------------------------
# Hard bounces retire the row
# ---------------------------------------------------------------------------

def test_a_hard_bounce_retires_the_row():
    """Amazon SES has no RCPT TO stage, so this notice is the only thing that
    ever says the address is gone.

    Left unrecorded the firm stayed "contacted": a follow-up two weeks later to
    a mailbox that does not exist, and exclusion from every later campaign as
    already written to.
    """
    db = _DB({"a": [_row(1, "a"), _row(2, "a", "tot@firma.de")]})

    report = ReplyCheck(
        db, ScanState(), _scanner_factory(bounced=(2,))
    ).run([_group("a")])

    assert report.bounced == 1
    assert report.recorded == 0
    assert (2, "failed", "a") in db.written
    assert "5.1.1" in db.reasons[2]
    assert "tot@firma.de" in db.reasons[2]


def test_a_reply_and_a_bounce_in_one_pass_are_both_recorded():
    db = _DB({"a": [_row(1, "a"), _row(2, "a")]})

    report = ReplyCheck(
        db, ScanState(), _scanner_factory(matched=(1,), bounced=(2,))
    ).run([_group("a")])

    assert report.recorded == 1 and report.bounced == 1
    assert (1, "in_process", "a") in db.written
    assert (2, "failed", "a") in db.written


def test_a_bounce_that_cannot_be_written_withholds_the_watermark():
    """Same rule as an unrecorded reply: a mark saved over a lost write hides
    the message for good."""
    db = _DB({"a": [_row(1, "a")]}, fail_write_ids=(1,))
    state = ScanState()

    report = ReplyCheck(
        db, state, _scanner_factory(bounced=(1,))
    ).run([_group("a")])

    assert report.bounced == 0
    assert report.marks_withheld, "a failed write must not advance the watermark"
