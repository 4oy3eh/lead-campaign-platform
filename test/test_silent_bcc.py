#!/usr/bin/env python3
"""Tests for the SMTP envelope: UI field → config resolution → MIME header → RCPT TO.

Covers the five layers an outgoing mail has to survive:
  0. UI persistence     — the Company tab field reaches ``profile.json``
  1. Config resolution  — per-profile ``smtp.silent_bcc`` vs global ``monitoring.silent_bcc``
  2. MIME assembly      — ``EmailWorker._build_mime`` / followup workers set the BCC header
  3. SMTP delivery      — ``smtp_send`` hands the addresses to RCPT TO and strips the header
  4. Sender probe       — ``verify_sender`` and ``EmailWorker._smtp_preflight`` settle
                          whether the relay accepts the profile's From-address at all

Run:
    python -m pytest test/test_silent_bcc.py -v
"""

import os
import smtplib
import socket
import sys
import threading
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest  # noqa: E402

from shared.campaign_run_config import build_smtp_config  # noqa: E402
from shared.smtp_sender import (  # noqa: E402
    intended_recipients,
    NoRecipientsError,
    SenderRejectedError,
    envelope_recipients,
    normalize_bcc,
    smtp_send,
    verify_sender,
)
from workers.email_worker import EmailWorker  # noqa: E402

# ============================================================================
# Fake SMTP server — minimal ESMTP, records envelope + payload
# ============================================================================


class FakeSMTPServer(threading.Thread):
    """Single-connection ESMTP server that records MAIL FROM / RCPT TO / DATA.

    Args:
        reject: Recipient addresses to answer with 550 (simulates a mailbox
            the provider refuses, e.g. a typo in the Silent BCC field).
    """

    def __init__(self, reject: tuple = ()):
        super().__init__(daemon=True)
        self.reject = {a.lower() for a in reject}
        self.mail_from: str | None = None
        self.rcpt_to: list[str] = []
        self.accepted: list[str] = []
        self.data: str = ""
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind(("127.0.0.1", 0))
        self._sock.listen(1)
        self.port = self._sock.getsockname()[1]

    def run(self) -> None:
        conn, _ = self._sock.accept()
        stream = conn.makefile("rwb")
        stream.write(b"220 fake.local ESMTP\r\n")
        stream.flush()
        while True:
            line = stream.readline()
            if not line:
                break
            cmd = line.decode("utf-8", "replace").strip()
            upper = cmd.upper()
            if upper.startswith("EHLO") or upper.startswith("HELO"):
                stream.write(b"250-fake.local\r\n250-AUTH PLAIN LOGIN\r\n250 HELP\r\n")
            elif upper.startswith("AUTH"):
                stream.write(b"235 2.7.0 Authentication successful\r\n")
            elif upper.startswith("MAIL FROM"):
                self.mail_from = cmd.split(":", 1)[1].strip().strip("<>").split()[0]
                stream.write(b"250 OK\r\n")
            elif upper.startswith("RCPT TO"):
                raw = cmd.split(":", 1)[1].strip().strip("<>").split()
                addr = raw[0] if raw else ""
                self.rcpt_to.append(addr)
                if not addr:
                    # Real MTAs answer 501/550 to an empty recipient.
                    stream.write(b"501 5.1.3 Bad recipient address syntax\r\n")
                    stream.flush()
                    continue
                if addr.lower() in self.reject:
                    stream.write(b"550 5.1.1 No such user\r\n")
                else:
                    self.accepted.append(addr)
                    stream.write(b"250 OK\r\n")
            elif upper == "DATA":
                if not self.accepted:
                    # Postfix's own wording. A client only ever sees this by
                    # reaching DATA with an empty recipient list — the masked
                    # failure ``envelope_recipients`` exists to prevent.
                    stream.write(b"554 5.5.1 Error: no valid recipients\r\n")
                    stream.flush()
                    continue
                stream.write(b"354 End with <CR><LF>.<CR><LF>\r\n")
                stream.flush()
                chunks = []
                while True:
                    dline = stream.readline()
                    if not dline or dline in (b".\r\n", b".\n"):
                        break
                    chunks.append(dline)
                self.data = b"".join(chunks).decode("utf-8", "replace")
                stream.write(b"250 OK: queued\r\n")
            elif upper == "QUIT":
                stream.write(b"221 Bye\r\n")
                stream.flush()
                break
            else:
                stream.write(b"250 OK\r\n")
            stream.flush()
        try:
            conn.close()
        finally:
            self._sock.close()


@pytest.fixture
def fake_smtp(monkeypatch):
    """Start a FakeSMTPServer and neutralise STARTTLS (no certs in tests)."""
    monkeypatch.setattr(
        smtplib.SMTP, "starttls", lambda self, *a, **k: (220, b"ready"), raising=True
    )

    servers: list[FakeSMTPServer] = []

    def _start(reject: tuple = ()) -> FakeSMTPServer:
        server = FakeSMTPServer(reject=reject)
        server.start()
        servers.append(server)
        return server

    yield _start

    for srv in servers:
        srv.join(timeout=2)


def _smtp_conf(port: int, silent_bcc) -> dict:
    return {
        "smtp_host": "127.0.0.1",
        "smtp_port": port,
        "smtp_user": "sender@firma-a.de",
        "smtp_password": "secret",
        "from_email": "sender@firma-a.de",
        "from_name": "Firma A",
        "silent_bcc": silent_bcc,
    }


# ============================================================================
# Layer 2 — MIME assembly (EmailWorker._build_mime, called unbound on a stub)
# ============================================================================


def _build_mime(
    smtp_config: dict,
    recipient: str = "kunde@example.de",
    pdf_paths: list | None = None,
    static_attachments: list | None = None,
):
    """Call EmailWorker._build_mime without constructing a QThread.

    The signature is stubbed out: these tests are about the envelope, and the
    real ``_build_signature`` would read the machine's app-data profile dir.
    """
    worker = SimpleNamespace(
        smtp_config=smtp_config,
        test_mode=False,
        profile_name="uuid-1234",
        pdf_profile_name="Firma A",
        snapshot_dir=None,
        static_attachments=static_attachments or [],
        _profile_data={},
        _attach_static_file=EmailWorker._attach_static_file,
        _build_signature=lambda: ("", "", []),
    )
    return EmailWorker._build_mime(
        worker,
        company={"firma": "Kunde GmbH"},
        recipient_email=recipient,
        original_email=recipient,
        subject="Betreff",
        email_body="Guten Tag",
        pdf_paths=pdf_paths or [],
        letter1_str="01.01.2026",
        letter2_str="15.01.2026",
    )


def test_build_mime_carries_the_invisible_reply_marker():
    """email_1 must come back identifiable from a reply's quoted body.

    The marker's token is the local part of this mail's Message-ID, which is
    what ``mark_email_sent`` stores in ``smtp_message_id`` — that is the whole
    chain workers/reply_scanner.py walks back when a reply arrives without
    In-Reply-To, from another address or with a rewritten subject.
    """
    from workers.reply_scanner import reply_token

    msg = _build_mime(_smtp_conf(0, []))
    token = reply_token(msg["Message-ID"])
    assert token
    html = [p for p in msg.walk() if p.get_content_type() == "text/html"][0]
    html_body = html.get_payload(decode=True).decode("utf-8")
    assert f"Ref: {token}" in html_body
    assert "display:none" in html_body
    # Invisible means invisible: the plain alternative stays clean, which is
    # why the token was dropped from the body in the first place.
    plain = [p for p in msg.walk() if p.get_content_type() == "text/plain"][0]
    assert "Ref:" not in plain.get_payload(decode=True).decode("utf-8")


def test_build_mime_sets_bcc_from_list():
    msg = _build_mime(_smtp_conf(0, ["monitor@firma-a.de", "chef@firma-a.de"]))
    assert msg["BCC"] == "monitor@firma-a.de, chef@firma-a.de"


def test_build_mime_sets_bcc_from_comma_string():
    msg = _build_mime(_smtp_conf(0, "monitor@firma-a.de, chef@firma-a.de"))
    assert msg["BCC"] == "monitor@firma-a.de, chef@firma-a.de"


def test_build_mime_no_bcc_header_when_not_configured():
    assert _build_mime(_smtp_conf(0, []))["BCC"] is None
    assert _build_mime(_smtp_conf(0, None))["BCC"] is None
    assert _build_mime(_smtp_conf(0, ""))["BCC"] is None


def test_build_mime_survives_missing_silent_bcc_key():
    """A profile saved before Silent BCC existed has no key at all."""
    conf = _smtp_conf(0, [])
    del conf["silent_bcc"]
    assert _build_mime(conf)["BCC"] is None


# ============================================================================
# Layer 3 — SMTP delivery
# ============================================================================


def test_smtp_send_delivers_to_bcc_recipients(fake_smtp):
    server = fake_smtp()
    conf = _smtp_conf(server.port, ["monitor@firma-a.de"])
    smtp_send(conf, _build_mime(conf, "kunde@example.de"))
    server.join(timeout=5)

    assert server.rcpt_to == ["kunde@example.de", "monitor@firma-a.de"]


def test_smtp_send_strips_bcc_header_from_delivered_message(fake_smtp):
    """The recipient must not see the monitoring address — that is the "silent" part."""
    server = fake_smtp()
    conf = _smtp_conf(server.port, ["monitor@firma-a.de"])
    smtp_send(conf, _build_mime(conf))
    server.join(timeout=5)

    headers = server.data.split("\r\n\r\n", 1)[0].lower()
    assert "bcc:" not in headers
    assert "monitor@firma-a.de" not in server.data


def test_smtp_send_handles_semicolon_separator(fake_smtp):
    """Outlook-style ';' input must not leak an empty 'RCPT TO:<>' into the envelope.

    Splitting on ',' alone leaves 'a@x.de; b@x.de' as one token. RFC 5322 reads
    ';' as the end of an address group, so getaddresses() yields an extra empty
    address and strict MTAs answer 501 — which can abort the whole transaction.
    """
    server = fake_smtp()
    conf = _smtp_conf(server.port, "monitor@firma-a.de; chef@firma-a.de")
    smtp_send(conf, _build_mime(conf))
    server.join(timeout=5)

    assert "" not in server.rcpt_to, f"empty recipient in envelope: {server.rcpt_to}"
    assert "chef@firma-a.de" in server.accepted


def test_smtp_send_does_not_raise_when_bcc_recipient_is_refused(fake_smtp):
    """A refused BCC address must not abort the campaign email."""
    server = fake_smtp(reject=("typo@firma-a.de",))
    conf = _smtp_conf(server.port, ["typo@firma-a.de"])
    smtp_send(conf, _build_mime(conf, "kunde@example.de"))
    server.join(timeout=5)

    assert "kunde@example.de" in server.accepted
    assert "typo@firma-a.de" not in server.accepted


# ============================================================================
# Layer 3 — the recipient that is also the Silent BCC
#
# Customer report (03.09.2026, profile "007 KMU UB Berater"): every mail of a
# test run failed with "SMTPDataError(554, '5.5.1 Error: no valid recipients')".
# Test mode redirected all six to pc@mxmuster.de, which was also the Silent BCC, so
# the envelope carried the same address twice. smtplib keys RCPT failures by
# address: two identical addresses refused once collapse to a single dict entry,
# its "everyone was refused" guard compares 1 against 2, and it sends DATA into
# an empty transaction. The provider's actual reason never reached the log.
# ============================================================================


def test_recipient_equal_to_silent_bcc_is_listed_once(fake_smtp):
    """The duplicate is what broke smtplib's guard — it must not reach RCPT twice."""
    server = fake_smtp()
    conf = _smtp_conf(server.port, ["kontrolle@firma-a.de"])
    smtp_send(conf, _build_mime(conf, "kontrolle@firma-a.de"))
    server.join(timeout=5)

    assert server.rcpt_to == ["kontrolle@firma-a.de"]
    assert server.accepted == ["kontrolle@firma-a.de"]


def test_refused_recipient_reports_the_real_reply_not_a_masked_554(fake_smtp):
    """The reason the provider gave must survive, duplicate or not.

    Before the envelope was deduplicated this raised SMTPDataError(554, 'no
    valid recipients') — true of the transaction, useless to the operator, and
    it hid the 550 that says which address the server actually objected to.
    """
    addr = "kontrolle@firma-a.de"
    server = fake_smtp(reject=(addr,))
    conf = _smtp_conf(server.port, [addr])

    with pytest.raises(smtplib.SMTPRecipientsRefused) as raised:
        smtp_send(conf, _build_mime(conf, addr))
    server.join(timeout=5)

    assert raised.value.recipients[addr][0] == 550
    assert b"No such user" in raised.value.recipients[addr][1]


def test_envelope_deduplicates_case_insensitively():
    """A BCC differing only in case is the same mailbox, not a second copy."""
    msg = _build_mime(_smtp_conf(0, ["Kunde@Example.DE"]), "kunde@example.de")
    assert envelope_recipients(msg) == ["kunde@example.de"]


def test_malformed_bcc_header_does_not_erase_the_customer():
    """One broken monitoring entry must not take the customer with it.

    ``getaddresses()`` answers a malformed *list* with a single empty address,
    so parsing To+Cc+Bcc jointly — as ``send_message()`` does — lets one bad
    Silent BCC value empty the whole envelope. Each header is parsed alone.

    What the broken Bcc header itself yields is the interpreter's call, not
    ours: CPython with the CVE-2023-27043 fix (3.11.10+, 3.12.6+, 3.13) drops
    it, older ones split it into its two addresses — as ``normalize_bcc``
    would. Only the customer's place in the envelope is asserted.
    """
    msg = _build_mime(_smtp_conf(0, []), "kunde@example.de")
    msg["BCC"] = "monitor@firma-a.de <chef@firma-a.de>"

    recipients = envelope_recipients(msg)
    assert recipients[0] == "kunde@example.de"
    assert set(recipients[1:]) <= {"monitor@firma-a.de", "chef@firma-a.de"}


def test_smtp_send_refuses_a_message_without_a_parsable_recipient():
    """Permanent by type: retrying the same headers cannot end differently."""
    conf = _smtp_conf(1, [])  # port never used — the guard fires before connecting
    with pytest.raises(NoRecipientsError):
        smtp_send(conf, _build_mime(conf, ""))


def test_no_recipients_error_is_classified_permanent():
    """EmailWorker must not spend 90s of retries on a message it cannot address."""
    from workers.email_worker import is_transient_send_error

    assert is_transient_send_error(NoRecipientsError("no recipient")) is False


# ============================================================================
# Layer 4 — sender probe
#
# The relay in the customer report accepted MAIL FROM with 250 and refused the
# sender at RCPT TO ("553 5.7.1 <…>: Sender address rejected: not owned by user
# <login>"), which is Postfix's default (smtpd_delay_reject = yes). The
# Settings dialog stopped at MAIL FROM, so it reported the sender as accepted
# while no mail could leave. Every probe here therefore has to reach RCPT TO —
# and none of them may deliver anything.
# ============================================================================


def test_verify_sender_accepts_a_sender_the_relay_allows(fake_smtp):
    server = fake_smtp()
    verify_sender(_smtp_conf(server.port, []))
    server.join(timeout=5)

    assert server.mail_from == "sender@firma-a.de"
    assert server.accepted == ["sender@firma-a.de"]


def test_verify_sender_delivers_nothing(fake_smtp):
    """It is run against live accounts, so it must never reach DATA."""
    server = fake_smtp()
    verify_sender(_smtp_conf(server.port, []))
    server.join(timeout=5)

    assert server.data == ""


def test_verify_sender_probes_the_login_mailbox_by_default(fake_smtp):
    """The account's own address cannot be refused for being unknown.

    Any other default could fail for a reason that has nothing to do with the
    sender, and abort a campaign that would have sent perfectly well.
    """
    server = fake_smtp()
    verify_sender(_smtp_conf(server.port, []))
    server.join(timeout=5)

    assert server.rcpt_to == ["sender@firma-a.de"]


def test_verify_sender_honours_an_explicit_probe_recipient(fake_smtp):
    """In test mode the campaign probes the address every mail will go to."""
    server = fake_smtp()
    verify_sender(_smtp_conf(server.port, []), "tester@firma-a.de")
    server.join(timeout=5)

    assert server.rcpt_to == ["tester@firma-a.de"]


def test_verify_sender_reports_a_refusal_at_the_rcpt_stage(fake_smtp):
    """The customer's failure: 250 at MAIL FROM, refused at RCPT TO."""
    server = fake_smtp(reject=("sender@firma-a.de",))

    with pytest.raises(SenderRejectedError) as raised:
        verify_sender(_smtp_conf(server.port, []))
    server.join(timeout=5)

    assert "550" in str(raised.value)
    assert "No such user" in str(raised.value)
    assert server.data == ""


def test_sender_rejected_error_is_classified_permanent():
    """An authorisation decision about the account will not change on retry."""
    from workers.email_worker import is_transient_send_error

    assert is_transient_send_error(SenderRejectedError("nope")) is False


def _preflight(smtp_conf: dict, test_mode: bool = False, test_email: str = ""):
    """Call EmailWorker._smtp_preflight without constructing a QThread."""
    from workers.email_worker import EmailWorker

    worker = SimpleNamespace(
        smtp_config=smtp_conf, test_mode=test_mode, test_email=test_email
    )
    return EmailWorker._smtp_preflight(worker)


def test_preflight_clears_a_campaign_whose_sender_is_accepted(fake_smtp):
    server = fake_smtp()
    assert _preflight(_smtp_conf(server.port, [])) is None
    server.join(timeout=5)


def test_preflight_blocks_a_campaign_whose_sender_is_refused(fake_smtp):
    """Without this the run pays a page fetch, a Gemini call and two PDFs per
    company to be told the same thing once per company."""
    server = fake_smtp(reject=("sender@firma-a.de",))
    reason = _preflight(_smtp_conf(server.port, []))
    server.join(timeout=5)

    assert reason is not None
    assert "No such user" in reason


def test_preflight_probes_the_test_address_in_test_mode(fake_smtp):
    server = fake_smtp()
    assert _preflight(
        _smtp_conf(server.port, []), test_mode=True, test_email="tester@firma-a.de"
    ) is None
    server.join(timeout=5)

    assert server.rcpt_to == ["tester@firma-a.de"]


def test_preflight_starts_the_campaign_when_the_probe_cannot_complete():
    """An unreachable server is not an answer — that is what the retries are for.

    Port 1 refuses the connection immediately, which is the cheapest stand-in
    for the network faults a scheduled campaign must survive.
    """
    assert _preflight(_smtp_conf(1, [])) is None


# ============================================================================
# Layer 1 — config resolution (per-profile vs global)
# ============================================================================


def test_build_smtp_config_uses_profile_value(make_config):
    cfg = make_config({"monitoring": {"silent_bcc": ["global@x.de"]}})
    profile = {"smtp": {"host": "mail.firma-b.de", "silent_bcc": ["firma-b@x.de"]}}
    assert build_smtp_config(profile, cfg)["silent_bcc"] == ["firma-b@x.de"]


@pytest.mark.parametrize("stored", [[], None, "", "MISSING"])
def test_build_smtp_config_falls_back_to_global_monitoring(stored, make_config):
    """Firms with no own entry inherit the global monitoring list."""
    cfg = make_config({"monitoring": {"silent_bcc": ["global@x.de"]}})
    smtp = {"host": "mail.firma-b.de"}
    if stored != "MISSING":
        smtp["silent_bcc"] = stored
    assert build_smtp_config({"smtp": smtp}, cfg)["silent_bcc"] == ["global@x.de"]


def test_build_smtp_config_empty_when_nothing_configured(make_config):
    cfg = make_config({})
    assert build_smtp_config({"smtp": {}}, cfg)["silent_bcc"] == []


def test_get_smtp_config_prefers_active_profile_silent_bcc(make_config):
    """The Followup tab reads this — it must see the active firm's own list."""
    manager = make_config({
        "smtp": {"host": "mail.firma-b.de", "silent_bcc": ["firma-b@x.de"]},
        "monitoring": {"silent_bcc": ["global@x.de"]},
    })

    assert manager.get_smtp_config()["silent_bcc"] == ["firma-b@x.de"]


def test_get_smtp_config_falls_back_to_global_silent_bcc(make_config):
    manager = make_config({
        "smtp": {"host": "mail.firma-b.de"},
        "monitoring": {"silent_bcc": ["global@x.de"]},
    })

    assert manager.get_smtp_config()["silent_bcc"] == ["global@x.de"]


# ============================================================================
# normalize_bcc — the shared parser used by every layer above
# ============================================================================


@pytest.mark.parametrize(
    "raw, expected",
    [
        (["a@x.de", "b@x.de"], ["a@x.de", "b@x.de"]),
        ("a@x.de, b@x.de", ["a@x.de", "b@x.de"]),
        ("a@x.de; b@x.de", ["a@x.de", "b@x.de"]),          # Outlook style
        ("a@x.de;b@x.de", ["a@x.de", "b@x.de"]),
        ("a@x.de\nb@x.de", ["a@x.de", "b@x.de"]),           # pasted column
        ("  a@x.de  ", ["a@x.de"]),
        ("<a@x.de>", ["a@x.de"]),
        ("a@x.de, A@X.de", ["a@x.de"]),                     # dedup, case-insensitive
        ("a@x.de, , b@x.de", ["a@x.de", "b@x.de"]),
        ("a@x.de, not-an-email", ["a@x.de"]),               # junk dropped
        (["a@x.de; b@x.de"], ["a@x.de", "b@x.de"]),         # list of dirty strings
        (None, []),
        ("", []),
        ([], []),
        (42, []),
    ],
)
def test_normalize_bcc(raw, expected):
    assert normalize_bcc(raw) == expected


# ============================================================================
# Persistence — saving SMTP must not drop the firm's Silent BCC
# ============================================================================


def _profile_manager(tmp_path):
    """Real ProfileManager backed by a temp store (no Qt / config needed)."""
    from shared.profile_manager import ProfileManager, ProfileStore

    manager = ProfileManager.__new__(ProfileManager)
    manager._store = ProfileStore(tmp_path / "profiles")
    return manager


def test_save_smtp_preserves_silent_bcc(tmp_path):
    """A caller that omits silent_bcc must not wipe the firm's stored list.

    The SMTP "Save" button in the Company tab builds its own smtp dict; before
    the merge, every save silently deleted the firm's Silent BCC.
    """
    manager = _profile_manager(tmp_path)
    manager._store.write_json(
        "Firma B",
        {"smtp": {"host": "old.de", "silent_bcc": ["monitor@x.de"], "imap_port": 993}},
    )

    manager.save_smtp("Firma B", {"host": "new.de", "user": "u@x.de"}, {"pdf_count": 1})

    stored = manager._store.read_json("Firma B")["smtp"]
    assert stored["silent_bcc"] == ["monitor@x.de"]
    assert stored["imap_port"] == 993
    assert stored["host"] == "new.de"


# ============================================================================
# Layer 0 — UI persistence: the Company tab field must reach profile.json
#
# The layers above were all green while the feature was broken end to end: the
# Silent BCC input was the only Settings-tab widget missing from dirty
# tracking, so an address typed by the user was discarded on the next tab
# switch and the firm silently kept inheriting the global monitoring list.
# ============================================================================

PROFILE = "Firma C"


@pytest.fixture
def company_tab(tmp_path, monkeypatch):
    """A real CompanyTab wired to a throwaway app-data dir."""
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

    import config_manager as cm
    import shared.attachment_library as al
    import shared.paths as paths
    import shared.profile_manager as pm_mod
    import workers.template_loader as tl_mod

    for module in (paths, pm_mod, tl_mod, al):
        monkeypatch.setattr(module, "get_app_data_dir", lambda: tmp_path)

    from PyQt6.QtWidgets import QApplication, QMessageBox

    import ui.tabs.company_tab as ct

    config = cm.ConfigManager(config_file=str(tmp_path / "config.json"))
    config.settings.monitoring.silent_bcc = ["global@x.de"]

    loader = tl_mod.TemplateLoader()
    manager = pm_mod.ProfileManager(
        config, loader, store=pm_mod.ProfileStore(tmp_path / "profiles")
    )
    manager.create_profile(PROFILE)
    config.settings.active_profile = PROFILE

    # Success/error dialogs would block a headless run.
    for name in ("information", "warning", "critical"):
        monkeypatch.setattr(ct.QMessageBox, name, staticmethod(lambda *a, **k: QMessageBox.StandardButton.Ok))

    app = QApplication.instance() or QApplication([])
    tab = ct.CompanyTab(config, loader, manager)
    tab.show()
    app.processEvents()
    try:
        yield SimpleNamespace(tab=tab, app=app, profiles=manager, config=config)
    finally:
        tab.close()


def _type_silent_bcc(ctx, text: str) -> None:
    """Type *text* into the Silent BCC field and move focus away.

    ``setText`` leaves QLineEdit's internal "edited" flag clear, so Qt would
    not emit ``editingFinished`` on focus-out — only real key events reproduce
    what the user does.
    """
    from PyQt6.QtCore import Qt
    from PyQt6.QtTest import QTest

    field = ctx.tab.silent_bcc_input
    field.setFocus()
    ctx.app.processEvents()
    field.selectAll()
    QTest.keyClick(field, Qt.Key.Key_Delete)
    if text:
        QTest.keyClicks(field, text)
    ctx.tab.smtp_host_input.setFocus()   # what clicking another tab does
    ctx.app.processEvents()


def _stored_bcc(ctx):
    return (ctx.profiles._store.read_json(PROFILE).get("smtp") or {}).get("silent_bcc")


def test_typed_address_is_saved_without_pressing_save(company_tab):
    """The regression: leaving the field must persist it, not drop it."""
    _type_silent_bcc(company_tab, "chef@firma-c.de")

    assert _stored_bcc(company_tab) == ["chef@firma-c.de"]


def test_typed_address_reaches_the_send_path(company_tab):
    """What the campaign resolves must be the firm's address, not the global one."""
    _type_silent_bcc(company_tab, "chef@firma-c.de")

    profile_data = company_tab.profiles.load_profile(PROFILE)
    resolved = build_smtp_config(profile_data, company_tab.config)

    assert resolved["silent_bcc"] == ["chef@firma-c.de"]
    assert _build_mime(_smtp_conf(0, resolved["silent_bcc"]))["BCC"] == "chef@firma-c.de"


def test_auto_save_keeps_the_other_smtp_fields(company_tab):
    """Only the silent_bcc key is written — a half-typed host must not leak in."""
    company_tab.profiles.save_smtp(PROFILE, {"host": "mail.firma-c.de", "port": 465}, {})

    _type_silent_bcc(company_tab, "chef@firma-c.de")

    stored = company_tab.profiles._store.read_json(PROFILE)["smtp"]
    assert stored["silent_bcc"] == ["chef@firma-c.de"]
    assert stored["host"] == "mail.firma-c.de"
    assert stored["port"] == 465


def test_typed_address_does_not_raise_a_false_unsaved_prompt(company_tab):
    """The field saves itself, so it must not mark the form dirty."""
    _type_silent_bcc(company_tab, "chef@firma-c.de")

    assert company_tab.tab._dirty is False


def test_cleared_field_falls_back_to_the_global_list(company_tab):
    """Intended behaviour: an empty firm list inherits monitoring.silent_bcc."""
    _type_silent_bcc(company_tab, "chef@firma-c.de")
    _type_silent_bcc(company_tab, "")

    assert _stored_bcc(company_tab) == []
    profile_data = company_tab.profiles.load_profile(PROFILE)
    assert build_smtp_config(profile_data, company_tab.config)["silent_bcc"] == ["global@x.de"]


# ============================================================================
# Layer 3 — a refused ADDRESSEE is not the same as a refused copy
#
# The Silent BCC copy to the customer's own mailbox is on for every campaign,
# so the envelope practically always carries two addresses. smtplib raises
# only when the server refuses ALL of them, so a firm whose mailbox no longer
# exists was refused at RCPT TO while the copy was accepted - and smtp_send
# returned normally. The firm was then written down as contacted, queued for a
# follow-up two weeks later, and excluded from every later campaign.
# ============================================================================


def test_a_refused_addressee_fails_the_send_even_when_the_copy_got_through(fake_smtp):
    """The whole point: nothing reached the firm, so this is not a send."""
    server = fake_smtp(reject=("kunde@example.de",))
    conf = _smtp_conf(server.port, ["kontrolle@firma-a.de"])

    with pytest.raises(smtplib.SMTPRecipientsRefused) as excinfo:
        smtp_send(conf, _build_mime(conf, "kunde@example.de"))
    server.join(timeout=5)

    # The reply the server actually gave, for the address it actually refused.
    assert "kunde@example.de" in excinfo.value.recipients
    # The copy did get through - which is exactly why smtplib stayed silent.
    assert "kontrolle@firma-a.de" in server.accepted


def test_that_failure_is_permanent_so_the_firm_is_not_retried(fake_smtp):
    """A dead mailbox does not become alive on the second attempt."""
    from workers.email_worker import is_transient_send_error

    server = fake_smtp(reject=("kunde@example.de",))
    conf = _smtp_conf(server.port, ["kontrolle@firma-a.de"])
    with pytest.raises(smtplib.SMTPRecipientsRefused) as excinfo:
        smtp_send(conf, _build_mime(conf, "kunde@example.de"))
    server.join(timeout=5)

    assert is_transient_send_error(excinfo.value) is False


def test_a_send_with_no_copy_configured_still_fails_on_a_refusal(fake_smtp):
    """Without a Silent BCC smtplib raises by itself; the verdict must match."""
    server = fake_smtp(reject=("kunde@example.de",))
    conf = _smtp_conf(server.port, [])

    with pytest.raises(smtplib.SMTPRecipientsRefused):
        smtp_send(conf, _build_mime(conf, "kunde@example.de"))
    server.join(timeout=5)


def test_intended_recipients_excludes_the_monitoring_copy():
    """To and Cc are the letter's addressees; Bcc is a copy of it."""
    conf = _smtp_conf(0, ["kontrolle@firma-a.de"])
    msg = _build_mime(conf, "kunde@example.de")

    assert intended_recipients(msg) == ["kunde@example.de"]
    assert "kontrolle@firma-a.de" in envelope_recipients(msg)
