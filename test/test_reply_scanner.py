#!/usr/bin/env python3
"""Tests for reply detection (workers/reply_scanner.py) and its callers.

Pins down the audit findings of 2026-09-21 behind "the firm answered, the
followup went out anyway":

1. ReplyMatcher      — own BCC/Sent copies are not replies; "AW:" is a reply
                       prefix; X-Auto-Response-Suppress is not an auto-reply.
2. ImapSettings      — a separate reply mailbox overrides the SMTP login.
3. ReplyScanner      — every folder read-only via PEEK, no 1000-message cap,
                       UID parsing, failures raised instead of "0 replies".
4. Followup senders  — a failed check sends nothing; rows answered meanwhile
                       are skipped; Test Mode without an address refuses.
5. Answer signals   — the hidden Ref token (exact match without headers),
                       every open row of an answered firm is closed, bounces
                       are not answers, our own copies survive a rewritten
                       From, and the per-folder UID watermark.

Run:
    python -m pytest test/test_reply_scanner.py -v
"""

import email
from types import SimpleNamespace
import os
import sys
from datetime import date
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest  # noqa: E402

from shared.reply_mailbox import MailboxAccount  # noqa: E402
from workers.reply_scanner import (  # noqa: E402
    MAIL_ID_HEADER,
    ReplyCheckError,
    ReplyMatcher,
    ReplyScanner,
    ScanState,
    body_tokens,
    hidden_ref_html,
    is_reply_subject,
    message_body_text,
    reply_token,
)

OUR = "mara.beispiel@mxmuster.de"
RELAY = "mailing.mailbox@portal-service.example"
EMAIL1_ID = "<177.1.2@mxmuster.de>"
FOLLOWUP_ID = "<188.3.4@mxmuster.de>"


def _msg(**headers) -> email.message.Message:
    raw = "".join(f"{k.replace('_', '-')}: {v}\n" for k, v in headers.items()) + "\nbody"
    return email.message_from_string(raw)


def _account(host="imap.x", port=993, user=OUR, password="pw"):
    """The mailbox a scan is handed. Resolution lives in shared/reply_mailbox.py."""
    return MailboxAccount(host=host, port=port, user=user, password=password,
                          own=frozenset({OUR}), source="smtp")


def _reply_group(db_key="p"):
    """What MainWindow hands a sender: the mailbox plus who reads it."""
    from shared.reply_mailbox import MailboxGroup

    return MailboxGroup(account=_account(), profiles=("Firma",), db_keys=(db_key,))


def _record(rec_id=7, address="kunde@firma.de", status="sent_2"):
    return {
        "id": rec_id, "company_id": rec_id, "recipient_email": address,
        "smtp_message_id": EMAIL1_ID, "followup_message_id": FOLLOWUP_ID,
        "sent_at": "2026-09-01T10:00:00", "status": status,
    }


# ============================================================================
# 1. ReplyMatcher
# ============================================================================


class TestReplyMatcher:
    def setup_method(self):
        self.matcher = ReplyMatcher([_record()], {OUR, RELAY})

    def test_own_bcc_copy_of_followup_is_not_a_reply(self):
        """The followup's BCC/Sent copy carries In-Reply-To of email_1."""
        own_copy = _msg(From=f"Mara <{OUR}>", To="kunde@firma.de",
                        Subject="Re: Zusammenarbeit", In_Reply_To=EMAIL1_ID,
                        References=EMAIL1_ID)
        assert self.matcher.classify(own_copy) == ("own", [])

    def test_in_reply_to_matches(self):
        reply = _msg(From="kunde@firma.de", To=OUR, Subject="Re: x", In_Reply_To=EMAIL1_ID)
        verdict, recs = self.matcher.classify(reply)
        assert verdict == "reply" and recs[0]["id"] == 7

    def test_reply_to_followup_matches_via_references(self):
        reply = _msg(From="other@firma.de", To=OUR, Subject="x",
                     References=f"{EMAIL1_ID} {FOLLOWUP_ID}")
        assert self.matcher.classify(reply)[0] == "reply"

    def test_message_id_without_brackets_and_other_case(self):
        reply = _msg(From="kunde@firma.de", To=OUR, Subject="x",
                     In_Reply_To=EMAIL1_ID.strip("<>").upper())
        assert self.matcher.classify(reply)[0] == "reply"

    def test_german_aw_reply_without_threading_headers(self):
        reply = _msg(From="Kunde <kunde@firma.de>", To=OUR, Subject="AW: Zusammenarbeit")
        assert self.matcher.classify(reply)[0] == "reply"

    def test_reply_subject_not_addressed_to_us_is_ignored(self):
        reply = _msg(From="kunde@firma.de", To="someone@else.de", Subject="AW: x")
        assert self.matcher.classify(reply)[0] == "none"

    def test_ticket_system_reply_with_suppress_header_counts(self):
        """X-Auto-Response-Suppress asks US not to auto-reply — a person wrote it."""
        reply = _msg(From="kunde@firma.de", To=OUR, Subject="Re: x [Ticket#1]",
                     In_Reply_To=EMAIL1_ID, X_Auto_Response_Suppress="All")
        assert self.matcher.classify(reply)[0] == "reply"

    @pytest.mark.parametrize("headers", [
        {"Auto_Submitted": "auto-replied"},
        {"Precedence": "bulk"},
        {"X_Autoreply": "yes"},
        {"Subject": "Automatische Antwort: Zusammenarbeit"},
    ])
    def test_automatic_replies_are_skipped(self, headers):
        base = {"From": "kunde@firma.de", "To": OUR, "In_Reply_To": EMAIL1_ID,
                "Subject": "Re: x"}
        base.update(headers)
        assert self.matcher.classify(_msg(**base))[0] == "auto"

    def test_address_shared_by_two_records_marks_both(self):
        matcher = ReplyMatcher([_record(1), _record(2)], {OUR})
        verdict, recs = matcher.classify(_msg(From="kunde@firma.de", To=OUR, Subject="Re: x"))
        assert verdict == "reply" and {r["id"] for r in recs} == {1, 2}

    @pytest.mark.parametrize("subject, expected", [
        ("Re: x", True), ("AW: x", True), ("RE: AW: x", True), ("Antw: x", True),
        ("Re[2]: x", True), ("SV: x", True), ("WG: x", False), ("FW: x", False),
        ("Rechnung: x", False), ("Zusammenarbeit", False), ("", False),
    ])
    def test_reply_prefixes(self, subject, expected):
        assert is_reply_subject(subject) is expected


# ============================================================================
# 2. ImapSettings / own addresses
# ============================================================================


# ============================================================================
# 3. ReplyScanner against a fake IMAP server
# ============================================================================


def _hdr(**headers) -> bytes:
    return "".join(f"{k.replace('_', '-')}: {v}\r\n" for k, v in headers.items()).encode()


class FakeImap:
    """Minimal imaplib stand-in: folders of raw headers, UID = position + 1."""

    def __init__(self, folders, list_lines, fail=(), uid_after_literal=False,
                 login_error=None):
        self.folders = folders
        self.list_lines = list_lines
        self.fail = set(fail)
        self.uid_after_literal = uid_after_literal
        self.login_error = login_error
        self.selected = None
        self.select_calls = []
        self.fetch_specs = []
        self.status_calls = []

    def login(self, user, password):
        if self.login_error:
            raise self.login_error

    def list(self):
        return "OK", self.list_lines

    #: True when the server has no STATUS command (the scanner must then read
    #: the folder as before instead of assuming "nothing new").
    no_status = False

    def status(self, mailbox, names):
        if self.no_status:
            raise OSError("STATUS not supported")
        name = mailbox.strip('"')
        if name in self.fail or name not in self.folders:
            # A real server refuses STATUS on a folder it will also refuse to
            # SELECT, so the scanner falls through and reports the failure.
            return "NO", [b"no such folder"]
        count = len(self.folders[name])
        self.status_calls.append(name)
        return "OK", [
            f'"{name}" (MESSAGES {count} UIDNEXT {count + 1} UIDVALIDITY 1)'.encode()
        ]

    def select(self, mailbox, readonly=False):
        name = mailbox.strip('"')
        self.select_calls.append((name, readonly))
        if name in self.fail or name not in self.folders:
            return "NO", [b"no such folder"]
        self.selected = name
        return "OK", [str(len(self.folders[name])).encode()]

    uid_search_empty = False  # True: SINCE matches nothing (all mail is older)

    def uid(self, command, *args):
        msgs = self.folders[self.selected]
        if command == "SEARCH":
            if self.uid_search_empty:
                return "OK", [b""]
            return "OK", [b" ".join(str(i + 1).encode() for i in range(len(msgs)))]
        assert command == "FETCH"
        uid_set, spec = args[0], args[1]
        self.fetch_specs.append(spec)
        data = []
        for uid in uid_set.split(","):
            raw = msgs[int(uid) - 1]
            if self.uid_after_literal:
                data.append((f"{uid} (BODY[HEADER] {{{len(raw)}}}".encode(), raw))
                data.append(f" UID {uid})".encode())
            else:
                data.append((f"{uid} (UID {uid} BODY[HEADER] {{{len(raw)}}}".encode(), raw))
                data.append(b")")
        return "OK", data

    def logout(self):
        pass


GMAIL_LIST = [
    b'(\\HasNoChildren) "/" "INBOX"',
    b'(\\All \\HasNoChildren) "/" "[Gmail]/Alle Nachrichten"',
    b'(\\HasNoChildren \\Sent) "/" "[Gmail]/Gesendet"',
    b'(\\HasNoChildren \\Junk) "/" "[Gmail]/Spam"',
    b'(\\HasNoChildren \\Trash) "/" "[Gmail]/Papierkorb"',
]
PLAIN_LIST = [
    b'(\\HasNoChildren) "." INBOX',
    b'(\\HasNoChildren) "." "INBOX.Kunden Antworten"',
    b'(\\HasNoChildren \\Sent) "." INBOX.Sent',
    b'(\\Noselect \\HasChildren) "." Archiv',
    b'(\\HasNoChildren \\Trash) "." INBOX.Trash',
]


def _scanner(fake, **kw):
    settings = _account()
    kw.setdefault("state", ScanState())  # in-memory: no watermark carried over
    return ReplyScanner(settings, {OUR}, imap_factory=lambda *a, **k: fake, **kw)


def _reply_hdr():
    return _hdr(From="kunde@firma.de", To=OUR, Subject="AW: x", In_Reply_To=EMAIL1_ID)


class TestReplyScanner:
    def test_reply_moved_to_subfolder_is_found_read_only(self):
        fake = FakeImap(
            {"INBOX": [_hdr(From="x@y.de", To=OUR, Subject="Hallo")],
             "INBOX.Kunden Antworten": [_reply_hdr()],
             "INBOX.Trash": []},
            PLAIN_LIST,
        )
        result = _scanner(fake).scan([_record()])
        assert [r["id"] for r in result.matched] == [7]
        # Sent and \Noselect folders are not opened; everything else read-only.
        # INBOX.Trash is empty, so STATUS answers for it and it is not opened
        # either - the customer's Junk/Trash/Archive are permanently empty.
        opened = [name for name, _ in fake.select_calls]
        assert opened == ["INBOX", "INBOX.Kunden Antworten"]
        assert result.unchanged_folders == ["INBOX.Trash"]
        assert all(readonly for _, readonly in fake.select_calls)
        assert all("BODY.PEEK[" in spec for spec in fake.fetch_specs)

    def test_gmail_scans_all_mail_spam_and_trash_not_labels(self):
        fake = FakeImap(
            {"[Gmail]/Alle Nachrichten": [], "[Gmail]/Spam": [_reply_hdr()],
             "[Gmail]/Papierkorb": []},
            GMAIL_LIST,
        )
        result = _scanner(fake).scan([_record()])
        assert result.folders == ["[Gmail]/Alle Nachrichten", "[Gmail]/Spam",
                                  "[Gmail]/Papierkorb"]
        assert len(result.matched) == 1

    def test_own_sent_copy_in_all_mail_is_ignored(self):
        own = _hdr(From=OUR, To="kunde@firma.de", Subject="Re: x", In_Reply_To=EMAIL1_ID)
        fake = FakeImap({"[Gmail]/Alle Nachrichten": [own]}, GMAIL_LIST[:2])
        result = _scanner(fake).scan([_record()])
        assert result.matched == [] and result.skipped_own == 1

    def test_no_1000_message_cap_and_uid_after_literal(self):
        noise = [_hdr(From=f"n{i}@y.de", To=OUR, Subject="x") for i in range(1500)]
        fake = FakeImap({"INBOX": [_reply_hdr()] + noise}, [b'(\\HasNoChildren) "." INBOX'],
                        uid_after_literal=True)
        result = _scanner(fake).scan([_record()])
        assert result.scanned == 1501
        assert len(result.matched) == 1

    def test_unreadable_secondary_folder_is_tolerated(self):
        fake = FakeImap({"INBOX": [_reply_hdr()]}, PLAIN_LIST,
                        fail={"INBOX.Kunden Antworten"})
        result = _scanner(fake).scan([_record()])
        assert len(result.matched) == 1
        assert "INBOX.Kunden Antworten" in result.failed_folders[0]

    def test_unreadable_inbox_raises(self):
        fake = FakeImap({"INBOX": []}, PLAIN_LIST, fail={"INBOX"})
        with pytest.raises(ReplyCheckError):
            _scanner(fake).scan([_record()])

    def test_login_failure_raises(self):
        fake = FakeImap({"INBOX": []}, PLAIN_LIST, login_error=OSError("refused"))
        with pytest.raises(ReplyCheckError, match="login failed"):
            _scanner(fake).scan([_record()])

    def test_missing_settings_raise_instead_of_zero_replies(self):
        scanner = ReplyScanner(_account(host="", user="", password=""), {OUR})
        with pytest.raises(ReplyCheckError, match="not configured"):
            scanner.scan([_record()])

    def test_completely_empty_mailbox_is_not_an_error(self):
        """An emptied mailbox is normal here, and used to raise.

        The customer's mailbox is emptied by whoever reads it: on 2026-09-21 it
        held nothing, two days later it held a reply. Refusing it turned "nobody
        has written yet" into a hard error — and did so *after* a scan that had
        worked, so the failure looked like a broken mailbox.
        """
        fake = FakeImap({"INBOX": [], "INBOX.Trash": [], "INBOX.Kunden Antworten": []},
                        PLAIN_LIST)
        result = _scanner(fake).scan([_record()])
        assert result.matched == [] and result.stored == 0
        assert result.folders, "the folders were still read"

    def test_mailbox_with_old_mail_only_is_fine(self):
        """Messages outside the search window still prove the mailbox is used."""
        fake = FakeImap({"INBOX": [_hdr(From="x@y.de", To=OUR, Subject="alt")]},
                        [b'(\\HasNoChildren) "." INBOX'])
        fake.uid_search_empty = True
        result = _scanner(fake).scan([_record()])
        assert result.matched == [] and result.stored == 1

    def test_nothing_pending_needs_no_connection(self):
        scanner = ReplyScanner(_account(host="", user="", password=""), {OUR})
        assert scanner.scan([]).matched == []

    def test_a_folder_with_no_new_uid_is_not_even_opened(self):
        """STATUS (UIDNEXT) answers "anything new?" without opening the folder.

        A periodic watch over a quiet mailbox runs every few minutes. Asking
        first turns a pass into one tiny command per folder instead of a SELECT,
        a SEARCH and a FETCH round trip each.
        """
        fake = FakeImap({"INBOX": [_reply_hdr()]}, [b'(\\HasNoChildren) "." INBOX'])
        state = ScanState()

        first = ReplyScanner(
            _account(), {OUR},
            imap_factory=lambda *a, **k: fake, state=state,
        ).scan([_record()])
        assert len(first.matched) == 1
        assert fake.select_calls, "the first pass has to read the folder"

        # A matched pass deliberately does not save the watermark, so mark this
        # folder as read the way a clean pass would.
        # remember(settings, folder, uidvalidity, since, highest_uid); the since
        # must not be LATER than the next scan's, or the mark is discarded as
        # "that pass looked at a narrower window than this one".
        state.remember(
            _account(), "INBOX", 1, date(2026, 1, 1), 1
        )
        fake.select_calls.clear()
        fake.fetch_specs.clear()
        fake.status_calls.clear()

        second = ReplyScanner(
            _account(), {OUR},
            imap_factory=lambda *a, **k: fake, state=state,
        ).scan([_record()])

        assert second.unchanged_folders == ["INBOX"]
        # It still counts as scanned - the question WAS asked and answered.
        assert second.folders == ["INBOX"] and second.complete
        assert second.matched == []
        assert fake.select_calls == [] and fake.fetch_specs == [], "but never read"
        assert fake.status_calls == ["INBOX"], "one cheap question, no more"

    def test_a_server_without_status_is_read_as_before(self):
        fake = FakeImap({"INBOX": [_reply_hdr()]}, [b'(\\HasNoChildren) "." INBOX'])
        fake.no_status = True
        result = _scanner(fake).scan([_record()])
        assert len(result.matched) == 1 and result.unchanged_folders == []

    def test_same_id_in_two_profiles_is_two_different_records(self):
        """One mailbox, many profiles: ``id`` alone does not identify a row.

        ``emails_sent_<profile>`` tables each have their own SERIAL, so id 1
        exists in dozens of them. De-duplicating matches by id would let the
        answer of one firm close a completely unrelated firm's row in another
        profile - and withhold a followup from someone who never wrote.
        """
        answered = {
            "id": 1, "company_id": 111, "recipient_email": "kunde@firma.de",
            "smtp_message_id": EMAIL1_ID, "sent_at": "2026-09-01T10:00:00",
            "status": "sent_1", "profile_name": "Firma A",
        }
        unrelated = {
            "id": 1, "company_id": 222, "recipient_email": "andere@anders.de",
            "smtp_message_id": "<999.9.9@mxmuster.de>", "sent_at": "2026-09-01T10:00:00",
            "status": "sent_1", "profile_name": "Firma B",
        }
        fake = FakeImap({"INBOX": [_reply_hdr()]},
                        [b'(\\HasNoChildren) "." INBOX'])
        result = _scanner(fake).scan([answered, unrelated])

        assert [(r["profile_name"], r["id"]) for r in result.matched] == [("Firma A", 1)]

    def test_one_firm_pending_in_two_profiles_is_closed_in_both(self):
        """The same firm answered the same person - both rows close.

        A followup from another of the customer's brands to someone who just
        replied is exactly the impression this check exists to avoid.
        """
        shared = dict(
            company_id=333, recipient_email="kunde@firma.de",
            sent_at="2026-09-01T10:00:00", status="sent_1",
        )
        rows = [
            {**shared, "id": 1, "smtp_message_id": EMAIL1_ID, "profile_name": "Firma A"},
            {**shared, "id": 1, "smtp_message_id": "<888.8.8@mxmuster.de>",
             "profile_name": "Firma B"},
        ]
        fake = FakeImap({"INBOX": [_reply_hdr()]},
                        [b'(\\HasNoChildren) "." INBOX'])
        result = _scanner(fake).scan(rows)

        assert sorted(r["profile_name"] for r in result.matched) == ["Firma A", "Firma B"]


# ============================================================================
# 4. Followup senders
# ============================================================================


class _FakeDB:
    """Just enough of the DB manager for the followup workers."""

    def __init__(self, pending, statuses):
        self.pending = pending
        self.statuses = statuses
        self.updates = []

    @property
    def sending(self):
        """This fake also plays the ``db.sending`` repository."""
        return self

    @property
    def followups(self):
        """This fake also plays the ``db.followups`` repository."""
        return self

    def get_pending_emails(self, profile_name=None):
        return list(self.pending)

    def get_pending_emails_all_profiles(self, db_keys):
        # The sending repository's contract: the rows of each profile, tagged.
        return [
            {**row, "profile_name": key}
            for key in db_keys
            for row in self.get_pending_emails(profile_name=key)
        ]

    def get_email_status(self, email_sent_id, profile_name=None):
        return self.statuses.get(email_sent_id)

    def update_email_status(self, email_sent_id, status, error_message=None, profile_name=None):
        self.updates.append((email_sent_id, status))
        self.statuses[email_sent_id] = status

    def update_scheduled_followup(self, *a, **k):
        pass


class _FailingScanner:
    def __init__(self, *a, **k):
        pass

    def scan(self, pending):
        raise ReplyCheckError("IMAP login failed")


class _NoRepliesScanner(_FailingScanner):
    def scan(self, pending):
        from workers.reply_scanner import ScanResult
        return ScanResult()


def _company(email_sent_id, name):
    return {"email_sent_id": email_sent_id, "company_id": email_sent_id,
            "company_name": name, "email": f"{name}@x.de",
            "smtp_message_id": EMAIL1_ID}


_QT_APP = None


def _keep_qt_app():
    """Create (once) and keep a reference to the Qt application — an
    unreferenced one is collected immediately."""
    global _QT_APP
    from PyQt6.QtCore import QCoreApplication

    _QT_APP = QCoreApplication.instance() or QCoreApplication([])


@pytest.fixture()
def manual_worker(monkeypatch, make_config):
    _keep_qt_app()
    import workers.followup_worker as fw

    monkeypatch.setattr(fw.FollowupSendWorker, "_load_profile_data", lambda self: {})

    def build(db, scanner, test_mode=False, test_email="t@x.de"):
        # The sender now runs the shared cycle; the scanner is substituted
        # inside it, one level down.
        import workers.reply_check as rc

        monkeypatch.setattr(rc, "ReplyScanner", scanner)
        monkeypatch.setattr(fw.WorkerBase, "open_dedicated_db", staticmethod(lambda s: (s, None)))
        worker = fw.FollowupSendWorker(
            companies=[_company(1, "A"), _company(2, "B")],
            smtp_config={"smtp_host": "h", "smtp_user": "u", "smtp_password": "p",
                         "from_email": OUR},
            campaign_settings={"delay_between_emails": 0},
            config=make_config({"test_mode": {"enabled": test_mode, "test_email": test_email}}),
            db_manager=db, pdf_dir=".", profile_name="p",
            reply_groups=lambda: [_reply_group()],
        )
        sent = []
        monkeypatch.setattr(worker, "_send_followup", lambda c: sent.append(c["company_name"]))
        return worker, sent

    return build


class TestManualFollowupWorker:
    def test_failed_reply_check_sends_nothing(self, manual_worker):
        db = _FakeDB([_record(1)], {1: "sent_1", 2: "sent_1"})
        worker, sent = manual_worker(db, _FailingScanner)
        errors = []
        worker.check_failed.connect(errors.append)
        worker.run()
        assert sent == [] and errors

    def test_row_answered_meanwhile_is_skipped(self, manual_worker):
        db = _FakeDB([], {1: "in_process", 2: "sent_1"})
        worker, sent = manual_worker(db, _NoRepliesScanner)
        skipped = []
        worker.company_skipped.connect(lambda i, n: skipped.append(n))
        worker.run()
        assert sent == ["B"] and skipped == ["A"]

    def test_reply_naming_an_unselected_row_still_stops_the_followup(self, manual_worker):
        """Firm A has two open rows; the reply threads to the one NOT selected.

        The pre-send check used to hand the scanner only the selected rows, so
        that Message-ID was unknown, the answer went unrecognised and the
        selected row got its followup anyway.
        """
        rows = [_row(1, 500, "A@x.de", "<one@x.de>"), _row(9, 500, "A@x.de", "<two@x.de>")]
        seen = {}

        class _SiblingScanner:
            def __init__(self, *a, **k):
                pass

            def scan(self, pending):
                from workers.reply_scanner import ScanResult

                seen["pending"] = sorted(r["id"] for r in pending)
                _verdict, recs = ReplyMatcher(pending, {OUR}).classify(
                    _msg(From="A@x.de", To=OUR, Subject="Ihr Schreiben",
                         In_Reply_To="<two@x.de>")
                )
                return ScanResult(matched=recs)

        db = _FakeDB(rows, {1: "sent_1", 2: "sent_1"})
        worker, sent = manual_worker(db, _SiblingScanner)
        worker.run()
        assert seen["pending"] == [1, 9]            # the whole pending set was scanned
        assert (1, "in_process") in db.updates      # the selected row was closed too
        assert sent == ["B"]                        # …so only the other firm got mail

    def test_test_mode_without_address_refuses(self, manual_worker):
        import workers.followup_worker as fw

        db = _FakeDB([], {})
        worker, _ = manual_worker(db, _NoRepliesScanner, test_mode=True, test_email="  ")
        with pytest.raises(ValueError, match="Test Mode"):
            fw.FollowupSendWorker._send_followup(worker, _company(1, "A"))


@pytest.fixture()
def scheduled_worker(monkeypatch, make_config):
    _keep_qt_app()
    import workers.followup_scheduled_worker as fsw

    def build(db, scanner, email_sent_ids=None):
        # The scanner is substituted inside the shared cycle, one level down.
        import workers.reply_check as rc

        monkeypatch.setattr(rc, "ReplyScanner", scanner)
        worker = fsw.FollowupScheduledWorker(
            followup_id=5, campaign_id=None, profile_id="pid", profile_name="P",
            config=make_config({"test_mode": {"enabled": False}}), db=db,
            email_sent_ids=email_sent_ids or [1, 2], delay_seconds=0,
        )
        worker._smtp_config = {"smtp_host": "h", "smtp_user": "u", "smtp_password": "p",
                               "from_email": OUR}
        worker._reply_groups = [_reply_group(db_key="pid")]
        sent = []
        monkeypatch.setattr(worker, "_send_one", lambda c, p: sent.append(c["company_name"]))
        return worker, sent

    return build


class _ScheduledDB(_FakeDB):
    def get_companies_for_followup_by_ids(self, ids, profile_name=None):
        return [_company(i, chr(64 + i)) for i in ids if self.statuses.get(i) == "sent_1"]


class TestScheduledFollowupWorker:
    def test_failed_reply_check_aborts_before_sending(self, scheduled_worker):
        db = _ScheduledDB([_record(1)], {1: "sent_1", 2: "sent_1"})
        worker, sent = scheduled_worker(db, _FailingScanner)
        with pytest.raises(ReplyCheckError):
            worker._run_impl()
        assert sent == []
        assert not worker.ran_to_completion()

    def test_full_run_is_complete_and_skips_answered(self, scheduled_worker):
        db = _ScheduledDB([], {1: "sent_1", 2: "sent_1"})
        worker, sent = scheduled_worker(db, _NoRepliesScanner)
        # A reply to A is marked between loading the list and sending.
        original = db.get_email_status
        db.get_email_status = lambda i, profile_name=None: (
            "in_process" if i == 1 else original(i)
        )
        worker._run_impl()
        assert sent == ["B"]
        assert worker.ran_to_completion()

    def test_stopped_run_is_not_complete(self, scheduled_worker):
        db = _ScheduledDB([], {1: "sent_1", 2: "sent_1"})
        worker, sent = scheduled_worker(db, _NoRepliesScanner)
        worker._send_one = lambda c, p: (sent.append(c["company_name"]), worker.stop())
        worker._run_impl()
        assert sent == ["A"]
        assert not worker.ran_to_completion()


# ============================================================================
# 5. Every signal that says "this firm answered"
# ============================================================================

REAL_ID = "<178669829017.15216.16687618205696715358@partnerportal-beispiel.example>"
REAL_TOKEN = "178669829017.15216.16687618205696715358"


def _row(rec_id, company_id, address, message_id, status="sent_1"):
    """One emails_sent row as get_pending_emails hands it over."""
    return {
        "id": rec_id, "company_id": company_id, "recipient_email": address,
        "smtp_message_id": message_id, "followup_message_id": None,
        "sent_at": "2026-09-01T10:00:00", "first_sent_at": "2026-08-14T11:04:00",
        "status": status,
    }


class TestReplyMarker:
    """The hidden token: written into our mail, read back out of the answer."""

    def test_token_is_the_message_id_local_part(self):
        assert reply_token(REAL_ID) == REAL_TOKEN
        assert reply_token("") == ""

    def test_marker_is_invisible_and_carries_both_ids(self):
        html = hidden_ref_html(FOLLOWUP_ID, EMAIL1_ID)
        assert "display:none" in html and "font-size:0" in html
        assert "Ref: 188.3.4" in html and "Ref: 177.1.2" in html

    def test_marker_is_empty_without_a_message_id(self):
        assert hidden_ref_html("", None or "") == ""

    def test_token_survives_a_quoted_printable_line_break(self):
        """The sender's client may split the quoted token across two lines."""
        raw = (b"From: kunde@firma.de\r\nContent-Type: text/plain\r\n\r\n"
               b"Ref: 178669829017.15216.166876=\r\n18205696715358\r\n")
        assert REAL_TOKEN in body_tokens(message_body_text(raw))

    def test_bare_token_is_found_without_the_label(self):
        assert body_tokens(f"<div>{REAL_TOKEN}</div>") == [REAL_TOKEN]


class TestAnsweredFirmKeepsEveryRowClosed:
    """A firm mailed more than once must not get a followup per extra row.

    Live data (2026-09-21): company 1267994 sits three times in one profile's
    emails_sent, all at sent_1 on info@kunden-beispiel.example with three different
    Message-IDs. A threaded reply named one of them, the other two stayed
    sent_1 — and that firm got two followups after answering.
    """

    ROWS = [
        _row(12, 1267994, "info@kunden-beispiel.example", "<a@x.de>"),
        _row(23, 1267994, "info@kunden-beispiel.example", "<b@x.de>"),
        _row(26, 1267994, "info@kunden-beispiel.example", REAL_ID),
    ]

    def setup_method(self):
        self.matcher = ReplyMatcher(self.ROWS, {OUR})

    def test_threaded_reply_marks_all_three(self):
        reply = _msg(From="info@kunden-beispiel.example", To=OUR, Subject="AW: x",
                     In_Reply_To=REAL_ID)
        verdict, recs = self.matcher.classify(reply)
        assert verdict == "reply" and {r["id"] for r in recs} == {12, 23, 26}

    def test_subject_fallback_marks_all_three_too(self):
        """The weaker signal must not cover more rows than the exact one."""
        reply = _msg(From="info@kunden-beispiel.example", To=OUR, Subject="AW: x")
        _verdict, recs = self.matcher.classify(reply)
        assert {r["id"] for r in recs} == {12, 23, 26}

    def test_second_address_of_the_same_company_is_closed_as_well(self):
        rows = [_row(1, 500, "info@firma.de", "<a@x.de>"),
                _row(2, 500, "kontakt@firma.de", "<b@x.de>")]
        matcher = ReplyMatcher(rows, {OUR})
        reply = _msg(From="info@firma.de", To=OUR, Subject="Re: x", In_Reply_To="<a@x.de>")
        _verdict, recs = matcher.classify(reply)
        assert {r["id"] for r in recs} == {1, 2}


class TestNotAnAnswer:
    """Messages that reached the mailbox but nobody typed."""

    def setup_method(self):
        self.matcher = ReplyMatcher([_record()], {OUR})

    def test_bounce_quoting_our_message_id_is_not_a_reply(self):
        """A DSN carries References of the failed mail — it is not an answer."""
        bounce = _msg(From="MAILER-DAEMON@mx.mailhost-beispiel.example", To=OUR,
                      Subject="Undelivered Mail Returned to Sender",
                      References=EMAIL1_ID)
        assert self.matcher.classify(bounce) == ("bounce", [])

    @pytest.mark.parametrize("headers", [
        {"Content_Type": 'multipart/report; report-type=delivery-status; boundary="b"'},
        {"X_Failed_Recipients": "kunde@firma.de"},
        {"Subject": "Unzustellbar: Zusammenarbeit"},
        {"From": "postmaster@firma.de"},
    ])
    def test_every_bounce_shape_is_recognised(self, headers):
        base = {"From": "kunde@firma.de", "To": OUR, "Subject": "Re: x",
                "In_Reply_To": EMAIL1_ID}
        base.update(headers)
        assert self.matcher.classify(_msg(**base))[0] == "bounce"

    def test_own_copy_with_a_rewritten_from_is_still_ours(self):
        """An SRS forwarder rewrites From; the Message-ID stays ours.

        Our own followup carries In-Reply-To of email_1, so a monitoring copy
        whose From is no longer recognisable used to be counted as the firm's
        reply — the silent-BCC failure, through a second door.
        """
        copy = _msg(From="mara.beispiel=mxmuster.de@srs.forwarder.net",
                    To="kunde@firma.de", Subject="Re: Zusammenarbeit",
                    Message_ID=FOLLOWUP_ID, In_Reply_To=EMAIL1_ID)
        assert self.matcher.classify(copy) == ("own", [])

    def test_null_sender_is_never_an_answer(self):
        notice = _msg(From="system@firma.de", To=OUR, Subject="Re: x",
                      Return_Path="<>", In_Reply_To=EMAIL1_ID)
        assert self.matcher.classify(notice)[0] == "auto"


class TestAmazonSesRewritesOurMessageId:
    """What still works once the transport replaces the Message-ID header.

    AWS documents that SES overwrites a supplied ``Message-ID`` (and ``Date``)
    with a value of its own. Every header-based signal in this module was
    written when the id this app generated was also the id that went out, so
    switching the delivery backend silently invalidates two of them at once.
    """

    #: Shape of what SES puts on the wire instead of ours.
    SES_ID = (
        "<0100019abcd1f2e-3d4c5b6a-7890-abcd-ef1234567890-000000"
        "@eu-central-1.amazonses.com>"
    )

    def setup_method(self):
        self.matcher = ReplyMatcher([_record()], {OUR})

    def test_the_marker_is_among_the_headers_the_scanner_fetches(self):
        """A marker the IMAP FETCH leaves behind can never be read.

        Reaches into the private field on purpose: the header name and the
        fetch list are two places that have to agree, and nothing else would
        notice them drifting apart.
        """
        from workers.reply_scanner import _HEADER_FIELDS

        assert MAIL_ID_HEADER.upper() in _HEADER_FIELDS

    def test_a_reply_is_still_matched_through_the_references_echo(self):
        """In-Reply-To names the id SES invented, which was never stored.

        The firm's client also echoes References, and our own id is in there
        because the sender puts it there — that is the only header rung left.
        """
        reply = _msg(From="kunde@firma.de", To=OUR, Subject="AW: Zusammenarbeit",
                     In_Reply_To=self.SES_ID,
                     References=f"{EMAIL1_ID} {self.SES_ID}")
        verdict, records = self.matcher.classify(reply)

        assert verdict == "reply"
        assert [r["id"] for r in records] == [7]

    def test_our_own_copy_is_still_recognised_through_the_marker(self):
        """The guard that would otherwise die the moment SES is switched on.

        Our followup carries In-Reply-To of mail 1, so a monitoring copy whose
        Message-ID is no longer ours and whose From an SRS forwarder rewrote
        looks exactly like the firm answering.
        """
        copy = _msg(From="mara.beispiel=mxmuster.de@srs.forwarder.net",
                    To="kunde@firma.de", Subject="Re: Zusammenarbeit",
                    Message_ID=self.SES_ID, In_Reply_To=EMAIL1_ID,
                    X_LCP_Mail_ID=FOLLOWUP_ID)

        assert self.matcher.classify(copy) == ("own", [])

    def test_without_the_marker_that_copy_is_taken_for_an_answer(self):
        """Pins WHY the marker is not optional rather than a nicety."""
        copy = _msg(From="mara.beispiel=mxmuster.de@srs.forwarder.net",
                    To="kunde@firma.de", Subject="Re: Zusammenarbeit",
                    Message_ID=self.SES_ID, In_Reply_To=EMAIL1_ID)

        assert self.matcher.classify(copy)[0] == "reply"

    def test_a_bounce_is_still_a_bounce(self):
        """_is_own is consulted before is_bounce, so the marker must not
        swallow a DSN. A standard report carries the failed mail in an
        attached part, not in its own headers."""
        bounce = _msg(From="MAILER-DAEMON@eu-central-1.amazonses.com", To=OUR,
                      Subject="Delivery Status Notification (Failure)",
                      References=EMAIL1_ID)

        assert self.matcher.classify(bounce)[0] == "bounce"


class TestHiddenTokenFindsWhatHeadersMiss:
    """The cases where every header-based signal fails at once."""

    def setup_method(self):
        self.matcher = ReplyMatcher([_row(26, 1267994, "info@kunden-beispiel.example", REAL_ID)],
                                    {OUR})

    def test_reply_from_a_colleagues_address(self):
        """We wrote to info@, the boss answers from his own address."""
        reply = _msg(From="k.beispiel@kunden-beispiel.example", To=OUR, Subject="AW: Angebot")
        assert self.matcher.classify(reply)[0] == "maybe"
        recs = self.matcher.match_body(f"... Ref: {REAL_TOKEN} ...")
        assert [r["id"] for r in recs] == [26]

    def test_reply_whose_subject_was_rewritten(self):
        """A ticket system replaces the subject: no Re:, no In-Reply-To."""
        reply = _msg(From="info@kunden-beispiel.example", To=OUR,
                     Subject="[Ticket#2026-1] Ihre Anfrage")
        assert self.matcher.classify(reply)[0] == "none"
        assert self.matcher.match_body(f"Ref: {REAL_TOKEN}")[0]["id"] == 26

    def test_an_unrelated_body_matches_nothing(self):
        assert self.matcher.match_body("Sehr geehrte Damen und Herren, Ref: 4711") == []


def _full_msg(body, **headers) -> bytes:
    """A complete message (headers + body) as a body fetch returns it."""
    headers.setdefault("Content-Type", "text/plain; charset=utf-8")
    head = "".join(f"{k.replace('_', '-')}: {v}\r\n" for k, v in headers.items())
    return f"{head}\r\n{body}\r\n".encode()


class CachingImap(FakeImap):
    """FakeImap that also answers UIDVALIDITY, so the watermark cache works."""

    uidvalidity = 42

    def response(self, name):
        if name == "UIDVALIDITY":
            return "UIDVALIDITY", [str(self.uidvalidity).encode()]
        return name, [None]


class TestScannerBodyPass:
    def test_reply_is_found_by_its_hidden_token_alone(self):
        """No In-Reply-To, no reply prefix, another address: still exact."""
        reply = _full_msg(
            f"Klingt interessant.\r\n\r\n> Ref: {REAL_TOKEN}",
            From="k.beispiel@kunden-beispiel.example", To=OUR, Subject="Ihr Schreiben",
        )
        fake = FakeImap({"INBOX": [reply]}, [b'(\\HasNoChildren) "." INBOX'])
        result = _scanner(fake, state=ScanState()).scan(
            [_row(26, 1267994, "info@kunden-beispiel.example", REAL_ID)]
        )
        assert [r["id"] for r in result.matched] == [26]
        assert result.body_checked == 1

    def test_our_own_copy_is_never_body_checked(self):
        own = _full_msg(f"Ref: {REAL_TOKEN}", From=OUR, To="info@kunden-beispiel.example",
                        Subject="Re: x", Message_ID=REAL_ID)
        fake = FakeImap({"INBOX": [own]}, [b'(\\HasNoChildren) "." INBOX'])
        result = _scanner(fake, state=ScanState()).scan(
            [_row(26, 1267994, "info@kunden-beispiel.example", REAL_ID)]
        )
        assert result.matched == [] and result.body_checked == 0
        assert result.skipped_own == 1


class TestScanStateLocation:
    """Where the watermark file lives.

    It used to sit inside the package, which in a frozen build is ``_internal/``
    and is replaced wholesale by every update - so the customer lost the
    watermark on every update and the next scan re-read the whole window.
    """

    def test_state_lives_in_the_writable_app_data_dir(self):
        from shared.paths import get_app_data_dir

        path = ScanState.default_path()
        assert path.is_relative_to(get_app_data_dir())
        assert path.name == "imap_scan_state.json"

    def test_an_existing_in_package_state_is_carried_over(self, tmp_path, monkeypatch):
        import shared.paths

        legacy = Path(__file__).resolve().parent.parent.joinpath(*ScanState._LEGACY_SUBPATH)
        monkeypatch.setattr(shared.paths, "get_app_data_dir", lambda: tmp_path)
        legacy.parent.mkdir(parents=True, exist_ok=True)
        existed = legacy.exists()
        backup = legacy.read_bytes() if existed else None
        legacy.write_text('{"h|u|INBOX": {"uidvalidity": 1, "uid": 7, "since": "2026-01-01"}}',
                          encoding="utf-8")
        try:
            state = ScanState.default()
            assert state.path == tmp_path / "cache" / "imap_scan_state.json"
            assert state.watermark(
                _account(host="h", user="u"), "INBOX", 1, date(2026, 6, 1)
            ) == 7
        finally:
            if backup is None:
                legacy.unlink(missing_ok=True)
            else:
                legacy.write_bytes(backup)


class TestScanWatermark:
    """Second scan of the same mailbox reads only what arrived since."""

    def _scan(self, fake, state, pending=None):
        """Scan, then do what a caller does once the matches are recorded."""
        result = _scanner(fake, state=state).scan(pending or [_record()])
        state.apply(_account(), result.folder_marks)
        return result

    def test_already_scanned_messages_are_not_read_again(self):
        fake = CachingImap({"INBOX": [_full_msg("hallo", From="x@y.de", To=OUR,
                                                Subject="Angebot")]},
                           [b'(\\HasNoChildren) "." INBOX'])
        state = ScanState()
        assert self._scan(fake, state).scanned == 1
        again = self._scan(fake, state)
        assert again.scanned == 0 and again.body_checked == 0
        # The mailbox is still known to hold mail, so nothing is "empty".
        assert again.stored == 1

    def test_new_mail_after_the_watermark_is_read(self):
        folder = [_full_msg("hallo", From="x@y.de", To=OUR, Subject="Angebot")]
        fake = CachingImap({"INBOX": folder}, [b'(\\HasNoChildren) "." INBOX'])
        state = ScanState()
        self._scan(fake, state)
        folder.append(_reply_hdr())
        result = self._scan(fake, state)
        assert result.scanned == 1 and [r["id"] for r in result.matched] == [7]

    def test_renumbered_folder_is_scanned_from_scratch(self):
        fake = CachingImap({"INBOX": [_reply_hdr()]}, [b'(\\HasNoChildren) "." INBOX'])
        state = ScanState()
        assert self._scan(fake, state).scanned == 1
        fake.uidvalidity = 99  # server rebuilt the folder: UIDs mean nothing now
        assert self._scan(fake, state).scanned == 1

    def test_an_older_pending_row_widens_the_window_again(self):
        fake = CachingImap({"INBOX": [_reply_hdr()]}, [b'(\\HasNoChildren) "." INBOX'])
        state = ScanState()
        self._scan(fake, state)
        older = dict(_record(), first_sent_at="2026-06-01T09:00:00")
        assert self._scan(fake, state, [older]).scanned == 1

    def test_watermark_is_persisted_and_read_back(self, tmp_path):
        """A file-backed state survives the process — the next run reuses it."""
        state = ScanState(tmp_path / "state.json")
        fake = CachingImap({"INBOX": [_full_msg("hallo", From="x@y.de", To=OUR,
                                                Subject="Angebot")]},
                           [b'(\\HasNoChildren) "." INBOX'])
        result = _scanner(fake, state=state).scan([_record()])
        state.apply(_account(), result.folder_marks)
        state.save()
        assert (tmp_path / "state.json").exists()
        # _record() went out 2026-09-01, so window and mark both start 08-31.
        assert ScanState(tmp_path / "state.json").watermark(
            _account(), "INBOX", 42, date(2026, 8, 31),
        ) == 1


class TestTheMarkNeverHidesAnUnrecordedReply:
    """The mark may only be advanced past messages already acted upon.

    Recording a match is the caller's job - it writes 'in_process' after scan()
    returns. A mark saved over an unrecorded match puts that UID below the
    watermark for good: the reply becomes invisible and the firm keeps receiving
    followups it already answered (code audit, 2026-09-26).

    This used to be handled by saving the state only when a pass matched
    NOTHING, which disabled the mechanism for exactly the passes it was built
    for. The scan now writes nothing at all and hands its marks out in
    ``ScanResult.folder_marks``; applying them is a separate, deliberate act by
    whoever recorded the matches.
    """

    def _unmatching_row(self):
        """A pending row the canned reply does not answer: other id, other address."""
        return dict(
            _record(),
            id=8,
            company_id=8,
            recipient_email="andere@firma.de",
            smtp_message_id="<other@mail>",
            followup_message_id=None,
        )

    def test_a_scan_writes_nothing_by_itself(self, tmp_path):
        """Not even a pass that matched nothing: the scan has no opinion on it."""
        path = tmp_path / "state.json"
        fake = CachingImap({"INBOX": [_full_msg("hallo", From="x@y.de", To=OUR,
                                                Subject="Angebot")]},
                           [b'(\\HasNoChildren) "." INBOX'])
        result = _scanner(fake, state=ScanState(path)).scan([_record()])

        assert result.matched == []
        assert result.folder_marks, "but it reports how far it read"
        assert not path.exists(), "the scan never persists"

    def test_the_marks_are_the_same_whether_or_not_anything_matched(self, tmp_path):
        """The old rule made them differ, which is what disabled the mechanism."""
        fake = CachingImap({"INBOX": [_reply_hdr()]}, [b'(\\HasNoChildren) "." INBOX'])
        matched = _scanner(fake, state=ScanState()).scan([_record()])
        unmatched = _scanner(fake, state=ScanState()).scan([self._unmatching_row()])

        assert [r["id"] for r in matched.matched] == [7]
        assert unmatched.matched == []
        assert matched.folder_marks == unmatched.folder_marks

    def test_the_reply_is_found_again_when_the_caller_never_recorded_it(self, tmp_path):
        """update_email_status failed, so the caller does not apply the marks."""
        path = tmp_path / "state.json"
        fake = CachingImap({"INBOX": [_reply_hdr()]}, [b'(\\HasNoChildren) "." INBOX'])
        # Each run builds its own state from the file, as the workers do.
        first = _scanner(fake, state=ScanState(path)).scan([_record()])
        second = _scanner(fake, state=ScanState(path)).scan([_record()])

        assert [r["id"] for r in first.matched] == [7]
        assert [r["id"] for r in second.matched] == [7]

    def test_the_window_stops_being_re_read_once_the_caller_applies_them(self, tmp_path):
        path = tmp_path / "state.json"
        fake = CachingImap({"INBOX": [_reply_hdr()]}, [b'(\\HasNoChildren) "." INBOX'])

        state = ScanState(path)
        result = _scanner(fake, state=state).scan([_record()])
        assert [r["id"] for r in result.matched] == [7]
        # What the service does once the rows are safely 'in_process'.
        state.apply(_account(), result.folder_marks)
        state.save()
        assert path.exists()

        again = _scanner(fake, state=ScanState(path)).scan([_record()])
        assert again.scanned == 0, "already classified, and the caller said so"


class TestSearchWindowSurvivesAFollowup:
    """mark_followup_sent moves sent_at; first_sent_at keeps the real day."""

    def test_window_starts_before_the_first_mail_not_the_followup(self):
        from workers.reply_scanner import record_date

        row = _row(1, 1, "kunde@firma.de", EMAIL1_ID, status="sent_2")
        row["sent_at"] = "2026-09-18T13:12:00"       # the followup
        row["first_sent_at"] = "2026-09-04T08:51:00"  # email_1
        assert record_date(row).isoformat() == "2026-09-04"
        assert ReplyScanner._since([row]).isoformat() == "2026-09-03"

    def test_rows_from_before_the_column_existed_still_work(self):
        from workers.reply_scanner import record_date

        assert record_date({"sent_at": "2026-09-04T08:51:00"}).isoformat() == "2026-09-04"


# ============================================================================
# 8. Delivery reports: which firm they condemn, and which they do not
# ============================================================================

def _dsn(status: str = "5.1.1", recipient: str = "kunde@firma.de",
         message_id: str = EMAIL1_ID, with_original: bool = True) -> bytes:
    """A multipart/report DSN in the shape RFC 3464 defines."""
    original = (
        f"From: {OUR}\r\nTo: {recipient}\r\nSubject: Zusammenarbeit\r\n"
        f"Message-ID: {message_id}\r\nContent-Type: text/html\r\n\r\n"
        f"<p>Guten Tag</p>{hidden_ref_html(message_id)}\r\n"
    )
    return (
        f"From: MAILER-DAEMON@mx.mailhost-beispiel.example\r\nTo: {OUR}\r\n"
        f"Subject: Undelivered Mail Returned to Sender\r\n"
        f'Content-Type: multipart/report; report-type=delivery-status; '
        f'boundary="b"\r\n\r\n'
        f"--b\r\nContent-Type: text/plain\r\n\r\nDelivery failed.\r\n"
        f"--b\r\nContent-Type: message/delivery-status\r\n\r\n"
        f"Final-Recipient: rfc822; {recipient}\r\nAction: failed\r\n"
        f"Status: {status}\r\n"
        + (f"--b\r\nContent-Type: message/rfc822\r\n\r\n{original}"
           if with_original else "")
        + "--b--\r\n"
    ).encode()


class TestDeliveryReports:
    """The signal that replaced RCPT TO when sending moved to Amazon SES."""

    def setup_method(self):
        self.matcher = ReplyMatcher([_record(status="sent_1")], {OUR})
        self.bounced = {}

    def _run(self, raw):
        ReplyScanner._match_bounce(
            SimpleNamespace(), raw, "INBOX", self.matcher, self.bounced
        )
        return list(self.bounced.values())

    def test_a_hard_bounce_is_matched_by_the_token_in_the_returned_original(self):
        """The stronger key: a DSN may rewrite or omit the recipient, but it
        embeds the message we sent, token and all."""
        found = self._run(_dsn("5.1.1"))

        assert [r["id"] for r in found] == [7]
        assert found[0]["bounce_status"] == "5.1.1"

    def test_a_hard_bounce_without_the_original_falls_back_to_the_address(self):
        """Plenty of relays return only the report part."""
        found = self._run(_dsn("5.1.1", with_original=False))

        assert [r["id"] for r in found] == [7]
        assert found[0]["bounce_recipient"] == "kunde@firma.de"

    @pytest.mark.parametrize("status", ["4.2.2", "4.4.1", "4.7.1"])
    def test_a_soft_bounce_retires_nobody(self, status):
        """A full mailbox or a greylisting relay says nothing about whether the
        address exists. Treating one as proof of death would retire a firm that
        is merely busy."""
        assert self._run(_dsn(status)) == []

    def test_a_bounce_for_a_firm_we_are_not_waiting_on_is_left_alone(self):
        """Guessing which row it belonged to would retire the wrong one."""
        assert self._run(_dsn("5.1.1", recipient="fremd@anderswo.de",
                              message_id="<999@x.de>", with_original=False)) == []

    def test_a_bounce_of_our_own_copy_leaves_the_firm_alone(self):
        """The report quotes the token, so it finds the firm's row even though
        the firm got its mail and only the Silent BCC address failed."""
        self.matcher = ReplyMatcher([_record(status="sent_1")], {OUR, "kopie@mxmuster.de"})

        assert self._run(_dsn("5.1.1", recipient="kopie@mxmuster.de")) == []

    def test_a_forwarded_address_that_fails_still_retires_the_firm(self):
        """A firm forwarding to a dead mailbox fails under an address we never
        wrote to, so the comparison is with our addresses, not with the row."""
        found = self._run(_dsn("5.1.1", recipient="weiter@anderswo.de"))

        assert [r["id"] for r in found] == [7]

    def test_the_same_bounce_twice_retires_one_row_once(self):
        self._run(_dsn("5.1.1"))
        self._run(_dsn("5.1.1"))

        assert len(self.bounced) == 1

    def test_an_unparsable_report_does_not_raise(self):
        """It is read inside the scan loop; a raise there loses the whole pass."""
        assert self._run(b"not an email at all") == []


# ============================================================================
# Replies the mailbox held on 2026-11-13 that the scanner did not close
# ============================================================================


class TestOneFirmStoredAsTwoCompanies:
    """A firm's second contact must not get a followup after the first answered.

    Live data (2026-10-07): bettina.muster@team-beispiel.example answered "ich gebe
    das an Herrn Exempel weiter". Peter.Exempel@team-beispiel.example was a
    different company row with a different address, so neither the company nor
    the address tied the two together and his row stayed at sent_1.
    """

    ROWS = [
        _row(167, 1268265, "bettina.muster@team-beispiel.example", "<a@x.de>"),
        _row(183, 1268284, "Peter.Exempel@team-beispiel.example", "<b@x.de>"),
        _row(200, 1300000, "info@andere-firma.de", "<c@x.de>"),
    ]

    def test_the_colleague_on_the_same_domain_is_closed_too(self):
        matcher = ReplyMatcher(self.ROWS, {OUR})
        reply = _msg(From="bettina.muster@team-beispiel.example", To=OUR,
                     Subject="Re: x", In_Reply_To="<a@x.de>")

        verdict, recs = matcher.classify(reply)

        assert verdict == "reply" and {r["id"] for r in recs} == {167, 183}

    def test_two_firms_on_a_freemail_domain_stay_two_firms(self):
        rows = [_row(1, 10, "mustermann@gmx.de", "<a@x.de>"),
                _row(2, 20, "musterfrau@gmx.de", "<b@x.de>")]
        matcher = ReplyMatcher(rows, {OUR})
        reply = _msg(From="mustermann@gmx.de", To=OUR, Subject="Re: x",
                     In_Reply_To="<a@x.de>")

        _verdict, recs = matcher.classify(reply)

        assert {r["id"] for r in recs} == {1}

    def test_a_chain_sharing_one_domain_is_not_silenced_by_one_branch(self):
        """Six branches of a franchise each answer for themselves."""
        rows = [_row(i, 100 + i, f"filiale{i}@kette.de", f"<m{i}@x.de>")
                for i in range(1, 7)]
        matcher = ReplyMatcher(rows, {OUR})
        reply = _msg(From="filiale1@kette.de", To=OUR, Subject="Re: x",
                     In_Reply_To="<m1@x.de>")

        _verdict, recs = matcher.classify(reply)

        assert {r["id"] for r in recs} == {1}

    def test_a_dead_mailbox_does_not_retire_the_colleague(self):
        """A hard bounce is about one address, not about the firm."""
        rows = [_row(167, 1268265, "bettina.muster@team-beispiel.example", REAL_ID),
                _row(183, 1268284, "Peter.Exempel@team-beispiel.example", "<b@x.de>")]
        matcher = ReplyMatcher(rows, {OUR})
        returned = f"Ref: {REAL_TOKEN}"

        assert {r["id"] for r in matcher.match_body(returned)} == {167, 183}
        assert {r["id"] for r in matcher.match_body(returned, by_domain=False)} == {167}


class TestNewMailInsteadOfAReply:
    """People answer by writing a fresh message as often as by pressing Reply.

    Live data (2026-10-09): kb@gruender-werk.example, mailed on 2026-09-14,
    wrote "Projektskizze für das Netzwerktreffen — anbei vorab ein Entwurf":
    no Re:, no In-Reply-To, no quote. The row stayed at sent_1.
    """

    AFTER = "Fri, 09 Oct 2026 14:04:00 +0200"
    BEFORE = "Mon, 03 Aug 2026 09:00:00 +0200"

    def setup_method(self):
        self.matcher = ReplyMatcher(
            [_row(127, 1268218, "kb@gruender-werk.example", "<a@x.de>")], {OUR})

    def _mail(self, **headers):
        base = {"From": "kb@gruender-werk.example", "To": OUR,
                "Subject": "Projektskizze für das Netzwerktreffen", "Date": self.AFTER}
        base.update(headers)
        return _msg(**base)

    def test_a_new_mail_from_the_address_we_wrote_to_is_an_answer(self):
        verdict, recs = self.matcher.classify(self._mail())

        assert verdict == "reply" and [r["id"] for r in recs] == [127]

    def test_it_counts_when_we_are_only_in_copy(self):
        """The real one went to the author directly, with our sender in Cc."""
        verdict, _recs = self.matcher.classify(
            self._mail(To="autor@solvaris.example", Cc=OUR))

        assert verdict == "reply"

    def test_a_mail_written_before_ours_answers_nothing(self):
        """The scan window starts at the mailbox's oldest pending row, so an
        old message of the firm is in it when a later campaign writes to them."""
        verdict, _recs = self.matcher.classify(self._mail(Date=self.BEFORE))

        assert verdict == "none"

    def test_a_mail_without_a_usable_date_answers_nothing(self):
        assert self.matcher.classify(self._mail(Date="gestern"))[0] == "none"

    def test_a_newsletter_from_that_address_is_not_an_answer(self):
        verdict, _recs = self.matcher.classify(
            self._mail(List_Unsubscribe="<mailto:abmelden@gruender-werk.example>"))

        assert verdict == "none"

    def test_a_new_mail_from_another_address_still_needs_the_token(self):
        """Only the exact address carries this much weight without a Re:."""
        verdict, _recs = self.matcher.classify(
            self._mail(From="buero@gruender-werk.example"))

        assert verdict == "none"

    def test_the_date_and_list_headers_are_among_those_fetched(self):
        from workers.reply_scanner import _HEADER_FIELDS

        assert {"DATE", "LIST-ID", "LIST-UNSUBSCRIBE"} <= set(_HEADER_FIELDS.split())
