"""What became of a mail when the SMTP dialogue ends badly.

A real ``smtplib`` client against a server on localhost that answers, or hangs
up, at one chosen point of the dialogue.
"""

from __future__ import annotations

import copy
import email.policy
import io
import smtplib
import socket
import threading
from email import message_from_bytes
from email.generator import BytesGenerator
from email.message import EmailMessage
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from pathlib import Path
from types import SimpleNamespace

import pytest

from shared.delivery_outcome import DeliveryUnknownError
from shared.smtp_sender import security_not_offered, smtp_send
from workers.email_worker import (
    EmailWorker,
    OutgoingEmail,
    fails_for_every_firm,
    is_transient_send_error,
)
from workers.followup_email_builder import deliver

#: The server closes the connection instead of answering.
HANG_UP = b""

ANSWERS = {
    "EHLO": b"250-mail.example\r\n250 AUTH PLAIN LOGIN\r\n",
    "AUTH": b"235 welcome\r\n",
    "MAIL": b"250 ok\r\n",
    "RCPT": b"250 ok\r\n",
    "DATA": b"354 go ahead\r\n",
    "text": b"250 queued\r\n",
    "RSET": b"250 ok\r\n",
    "QUIT": b"221 bye\r\n",
}


class Server(threading.Thread):
    """One SMTP session; *answers* replaces the usual answer at a point."""

    def __init__(self, answers: dict[str, bytes]) -> None:
        super().__init__(daemon=True)
        self.answers = ANSWERS | answers
        self.mails = 0
        self.commands: list[bytes] = []
        self.texts: list[bytes] = []
        self._socket = socket.create_server(("127.0.0.1", 0))
        self.port = self._socket.getsockname()[1]
        self.start()

    def run(self) -> None:
        connection, _ = self._socket.accept()
        with self._socket, connection, connection.makefile("rb") as lines:
            connection.sendall(b"220 mail.example\r\n")
            for line in lines:
                self.commands.append(line)
                command = line[:4].decode().strip().upper()
                answer = self.answers[command]
                if command == "DATA" and answer.startswith(b"354"):
                    connection.sendall(answer)
                    if self.answers.get("mid-text") == HANG_UP:
                        return
                    text = []
                    while (text_line := lines.readline()) != b".\r\n":
                        text.append(text_line)
                    self.texts.append(b"".join(text))
                    self.mails += 1
                    answer = self.answers["text"]
                if answer == HANG_UP:
                    return
                connection.sendall(answer)
                if command == "QUIT":
                    return


@pytest.fixture
def send(monkeypatch):
    """Send one mail to a server with the given answers; return the server."""
    monkeypatch.setattr(smtplib.SMTP, "starttls", lambda self, *a, **k: (220, b"ready"))

    def _send(answers: dict[str, bytes], text: str = "Guten Tag") -> Server:
        server = Server(answers)
        msg = MIMEMultipart()
        msg["From"], msg["To"] = "we@sender.example", "firm@customer.example"
        msg.attach(MIMEText(text))
        smtp_send({"smtp_host": "127.0.0.1", "smtp_port": server.port,
                   "smtp_user": "we@sender.example", "smtp_password": "pw"}, msg)
        return server

    return _send


@pytest.mark.parametrize("answer", [
    b"421 closing\r\n", b"500 what?\r\n", b"rubbish\r\n", b"2" * 9000 + b"\r\n", HANG_UP,
], ids=["421", "500", "rubbish", "endless", "hang up"])
def test_a_failed_quit_does_not_undo_an_accepted_mail(send, answer):
    assert send({"QUIT": answer}).mails == 1


def test_a_failed_quit_does_not_hide_a_refusal(send):
    """A 421 to QUIT reads as "try again", the refusal does not."""
    with pytest.raises(smtplib.SMTPDataError) as refusal:
        send({"text": b"554 spam\r\n", "QUIT": b"421 closing\r\n"})
    assert refusal.value.smtp_code == 554


@pytest.mark.parametrize("answers", [
    {"MAIL": HANG_UP}, {"RCPT": HANG_UP}, {"DATA": HANG_UP},
    {"DATA": b"421 later\r\n"}, {"text": b"451 later\r\n"},
], ids=str)
def test_a_mail_the_server_never_took_may_be_tried_again(send, answers):
    with pytest.raises(smtplib.SMTPException) as failure:
        send(answers)
    assert is_transient_send_error(failure.value)


@pytest.mark.parametrize("text", ["Guten Tag", "Guten Tag. " * 500_000], ids=["short", "long"])
@pytest.mark.parametrize("answers", [
    {"mid-text": HANG_UP}, {"text": HANG_UP}, {"text": b"rubbish\r\n"}, {"text": b"251 hm\r\n"},
    {"text": b"2" * 9000 + b"\r\n"},
], ids=["gone during the text", "gone after the text", "rubbish", "251", "endless"])
def test_once_the_text_is_under_way_only_a_refusal_is_certain(send, answers, text):
    with pytest.raises(DeliveryUnknownError) as failure:
        send(answers, text)
    assert not is_transient_send_error(failure.value)


def test_a_refused_text_is_certain(send):
    with pytest.raises(smtplib.SMTPDataError) as refusal:
        send({"text": b"554 spam\r\n"})
    assert not is_transient_send_error(refusal.value)


@pytest.mark.parametrize("answers, every_firm", [
    ({"MAIL": b"451 4.7.1 Sender rate limit exceeded, try later\r\n"}, True),
    ({"MAIL": b"421 4.7.0 too many connections\r\n"}, True),
    ({"RCPT": b"450 4.2.0 Greylisted, try again later\r\n"}, False),
], ids=["451 at MAIL", "421 at MAIL", "greylisted"])
def test_a_refusal_for_now_is_tried_again(send, answers, every_firm):
    """Both were filed failed after one attempt: a 4xx says "try again later"."""
    with pytest.raises(smtplib.SMTPException) as failure:
        send(answers)
    assert is_transient_send_error(failure.value)
    assert fails_for_every_firm(failure.value) is every_firm


@pytest.mark.parametrize("answers", [
    {"MAIL": b"550 5.7.1 not allowed\r\n"}, {"RCPT": b"550 5.1.1 unknown\r\n"},
], ids=["550 at MAIL", "550 at RCPT"])
def test_a_refusal_for_good_is_not_tried_again(send, answers):
    with pytest.raises(smtplib.SMTPException) as failure:
        send(answers)
    assert not is_transient_send_error(failure.value)


@pytest.mark.parametrize("answers, every_firm", [
    ({"EHLO": HANG_UP}, True), ({"MAIL": HANG_UP}, True),
    ({"RCPT": HANG_UP}, False), ({"DATA": HANG_UP}, False),
    ({"DATA": b"421 later\r\n"}, False), ({"text": b"451 later\r\n"}, False),
], ids=str)
def test_once_the_sender_was_accepted_the_server_was_reached(send, answers, every_firm):
    """A server that hung up at one firm's RCPT paused the whole campaign, again and again."""
    with pytest.raises(smtplib.SMTPException) as failure:
        send(answers)
    assert is_transient_send_error(failure.value)
    assert fails_for_every_firm(failure.value) is every_firm


def test_a_server_offering_no_login_we_speak_was_not_reached(send):
    """smtplib's plain SMTPException: raised by login(), before any mail transaction."""
    with pytest.raises(smtplib.SMTPException, match="No suitable authentication method") as failure:
        send({"EHLO": b"250-mail.example\r\n250 AUTH XOAUTH9\r\n"})
    assert type(failure.value) is smtplib.SMTPException
    assert is_transient_send_error(failure.value) and fails_for_every_firm(failure.value)


# ============================================================================
# Boundaries (found by mutation testing, docs/mutation_2026-12.md)
# ============================================================================


@pytest.mark.parametrize("answer, raised", [
    (b"400 try later\r\n", smtplib.SMTPDataError),
    (b"600 nonsense\r\n", DeliveryUnknownError),
], ids=["400 refuses", "600 is no reply code"])
def test_only_a_4xx_or_5xx_after_the_text_is_a_refusal(send, answer, raised):
    with pytest.raises(raised):
        send({"text": answer})


def test_the_mail_options_reach_the_server(monkeypatch):
    """A non-ASCII address needs SMTPUTF8 on MAIL FROM, which send_message adds.

    A bare MIMEMultipart, compat32 as the campaign builds it: send_message
    clones its policy with ``utf8=True`` for such an address, which compat32
    refuses without ``_Compat32WithSmtpUtf8`` (found with docs/mutation_2026-12.md).
    """
    monkeypatch.setattr(smtplib.SMTP, "starttls", lambda self, *a, **k: (220, b"ready"))
    server = Server({"EHLO": b"250-mail.example\r\n250-SMTPUTF8\r\n250 AUTH PLAIN LOGIN\r\n"})
    msg = MIMEMultipart()
    msg["From"], msg["To"] = "we@sender.example", "m\u00fcller@customer.example"
    msg.attach(MIMEText("Guten Tag"))
    smtp_send({"smtp_host": "127.0.0.1", "smtp_port": server.port,
               "smtp_user": "we@sender.example", "smtp_password": "pw"}, msg)
    mail_from = [line for line in server.commands if line.upper().startswith(b"MAIL FROM")]
    assert b"SMTPUTF8" in mail_from[0]


# ---------------------------------------------------------------------------
# A firm address that is not ASCII (SMTPUTF8, RFC 6531)
# ---------------------------------------------------------------------------

#: A server that offers SMTPUTF8, as Postfix 3.x does by default.
EHLO_SMTPUTF8 = b"250-mail.example\r\n250-8BITMIME\r\n250-SMTPUTF8\r\n250 AUTH PLAIN LOGIN\r\n"

#: Synthetic firm addresses: a non-ASCII local part and an umlaut domain (not punycode).
NON_ASCII_FIRMS = ["müller@kunde.example", "info@bäckerei-müller.example"]

SENDER = "we@sender.example"
PDF = b"%PDF-1.4\n" + bytes(range(256)) * 40 + b"\n%%EOF\n"


def _smtp_config(port: int) -> dict:
    return {"smtp_host": "127.0.0.1", "smtp_port": port, "smtp_user": SENDER,
            "smtp_password": "pw", "from_email": SENDER, "from_name": "Jörg Weiß",
            "silent_bcc": ["monitor@sender.example"]}


def _campaign_mail(recipient: str, port: int, tmp_path: Path) -> MIMEMultipart:
    """The mail EmailWorker._build_mime assembles: QP alternatives, a PDF, a Silent BCC."""
    letter = tmp_path / "Anschreiben.pdf"
    letter.write_bytes(PDF)
    worker = SimpleNamespace(
        smtp_config=_smtp_config(port), test_mode=False, static_attachments=[],
        _attach_static_file=EmailWorker._attach_static_file,
        _build_signature=lambda: ("", "", []),
    )
    msg = EmailWorker._build_mime(
        worker, company={"firma": "Bäckerei Müller"}, recipient_email=recipient,
        original_email=recipient, subject="Fördermittel für Ihre Bäckerei – " + "lang " * 12,
        email_body="Sehr geehrte Damen und Herren,{br}mit freundlichen Grüßen\n" * 30,
        pdf_paths=[str(letter)], letter1_str="01.01.2026", letter2_str="15.01.2026",
    )
    # Fixed boundaries, so two flattenings of the one message can be compared byte for byte.
    for number, part in enumerate(msg.walk()):
        if part.is_multipart():
            part.set_boundary(f"boundary-{number}")
    return msg


def _unstuffed(text: bytes) -> bytes:
    """The text as the client had it before dot-stuffing (RFC 5321, 4.5.2)."""
    return b"".join(line[1:] if line.startswith(b"..") else line
                    for line in text.splitlines(keepends=True))


@pytest.fixture
def no_tls(monkeypatch):
    """The localhost server speaks no TLS."""
    monkeypatch.setattr(smtplib.SMTP, "starttls", lambda self, *a, **k: (220, b"ready"))


@pytest.mark.parametrize("firm", NON_ASCII_FIRMS)
def test_a_non_ascii_firm_address_is_delivered_where_the_server_offers_smtputf8(
        no_tls, tmp_path, firm):
    """It raised TypeError (compat32 has no utf8): retried, then left sendable for good."""
    server = Server({"EHLO": EHLO_SMTPUTF8})
    msg = _campaign_mail(firm, server.port, tmp_path)
    smtp_send(_smtp_config(server.port), msg)
    server.join(timeout=5)

    assert server.mails == 1
    commands = [line.decode("utf-8") for line in server.commands]
    mail_from = next(line for line in commands if line.upper().startswith("MAIL"))
    assert "SMTPUTF8" in mail_from
    assert f"rcpt TO:<{firm}>\r\n" in commands
    received = message_from_bytes(_unstuffed(server.texts[0]), policy=email.policy.SMTPUTF8)
    # RFC 6532: the address stands in the header as it is, not as an encoded-word.
    assert f"To: {firm}\r\n".encode() in server.texts[0]
    assert received["To"] == firm
    assert received["Subject"] == msg["Subject"]
    assert received["Message-ID"] == msg["Message-ID"]
    assert received["Bcc"] is None
    attachment = next(part for part in received.walk()
                      if part.get_content_type() == "application/pdf")
    assert attachment.get_payload(decode=True) == PDF
    plain = next(part for part in received.walk() if part.get_content_type() == "text/plain")
    assert plain["Content-Transfer-Encoding"] == "quoted-printable"
    assert "mit freundlichen Grüßen" in plain.get_content()


@pytest.mark.parametrize("firm", NON_ASCII_FIRMS)
def test_without_smtputf8_a_non_ascii_firm_address_fails_for_this_firm(
        no_tls, tmp_path, firm):
    """The server cannot take this address at all: a failed row, the run goes on."""
    server = Server({})
    with pytest.raises(smtplib.SMTPNotSupportedError) as failure:
        smtp_send(_smtp_config(server.port), _campaign_mail(firm, server.port, tmp_path))
    server.join(timeout=5)

    assert server.mails == 0
    assert not is_transient_send_error(failure.value)
    assert not security_not_offered(failure.value)


@pytest.mark.parametrize("ehlo", [ANSWERS["EHLO"], EHLO_SMTPUTF8], ids=["plain", "SMTPUTF8"])
def test_an_ascii_mail_goes_out_byte_for_byte_as_before(no_tls, tmp_path, ehlo):
    """What smtplib transmitted for a compat32 message before SMTPUTF8 was handled.

    smtplib flattens a mail whose envelope is ASCII with ``BytesGenerator(out)``
    and the message's own policy, CRLF line endings, Bcc removed; the server's
    SMTPUTF8 offer does not change that.
    """
    server = Server({"EHLO": ehlo})
    msg = _campaign_mail("info@baeckerei.example", server.port, tmp_path)
    smtp_send(_smtp_config(server.port), msg)
    server.join(timeout=5)

    before = copy.copy(msg)
    del before["Bcc"]
    expected = io.BytesIO()
    BytesGenerator(expected, policy=email.policy.compat32).flatten(before, linesep="\r\n")
    assert _unstuffed(server.texts[0]) == expected.getvalue()
    assert all("SMTPUTF8" not in line.decode() for line in server.commands)


@pytest.mark.parametrize("firm", NON_ASCII_FIRMS)
def test_the_campaign_delivers_a_non_ascii_firm_address_in_one_attempt(
        no_tls, tmp_path, firm):
    """Not three attempts and LEFT_SENDABLE, as when the TypeError counted as transient."""
    server = Server({"EHLO": EHLO_SMTPUTF8})
    msg = _campaign_mail(firm, server.port, tmp_path)
    waits: list[int] = []
    worker = SimpleNamespace(
        smtp_config=_smtp_config(server.port), _running=True,
        status_changed=SimpleNamespace(emit=lambda *args: None),
        sleep_interruptible=waits.append,
        _pause_for_the_account=lambda exc: pytest.fail(f"paused: {exc!r}"),
        _out_of_attempts=lambda name, exc: EmailWorker._out_of_attempts(worker, name, exc),
    )
    outgoing = OutgoingEmail(msg=msg, recipient_email=firm, recipient_name="Bäckerei Müller",
                             pdf_count=1, letter1_str="01.01.2026", letter2_str="15.01.2026")

    assert EmailWorker._hand_over(worker, "Bäckerei Müller", outgoing) == (True, "")
    server.join(timeout=5)
    assert server.mails == 1 and waits == []


def test_a_follow_up_to_a_non_ascii_firm_address_is_delivered(no_tls):
    """Both follow-up senders build a compat32 MIMEMultipart and hand it over here too."""
    server = Server({"EHLO": EHLO_SMTPUTF8})
    msg = MIMEMultipart("mixed")
    msg["From"], msg["To"], msg["Subject"] = SENDER, NON_ASCII_FIRMS[1], "Re: Fördermittel"
    msg.attach(MIMEText("Guten Tag"))

    assert deliver(_smtp_config(server.port), msg, is_stopped=lambda: False) is None
    server.join(timeout=5)
    assert server.mails == 1


def test_a_message_that_already_speaks_smtputf8_is_handed_over_as_it_is(no_tls):
    """An EmailMessage (default policy) needs no help from the compat32 policy."""
    server = Server({"EHLO": EHLO_SMTPUTF8})
    msg = EmailMessage()
    msg["From"], msg["To"], msg["Subject"] = SENDER, NON_ASCII_FIRMS[0], "Grüße"
    msg.set_content("Guten Tag")
    smtp_send(_smtp_config(server.port), msg)
    server.join(timeout=5)

    assert server.mails == 1
    assert f"To: {NON_ASCII_FIRMS[0]}\r\n".encode() in server.texts[0]
