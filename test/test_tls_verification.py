"""The app trusts a mail server only with a certificate the system trusts.

Python's smtplib and imaplib do not check the server's certificate unless they
are handed an SSL context that does. Without one, anyone between the app and
the mail server could read the login and every mail. These tests run a mail
server on 127.0.0.1 with a self-signed certificate: nothing leaves the machine.
"""

from __future__ import annotations

import shutil
import socket
import ssl
import subprocess
import threading
from collections.abc import Iterable, Iterator
from email.mime.multipart import MIMEMultipart
from pathlib import Path

import pytest

import shared.smtp_sender as smtp_sender
from shared.i18n import tr
from shared.i18n_keys import K
from shared.reply_mailbox import MailboxAccount
from workers.mailbox_probe_worker import probe_imap, probe_smtp

_OPENSSL = shutil.which("openssl")


@pytest.fixture(scope="module")
def certificate(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, Path]:
    """A self-signed certificate for localhost and 127.0.0.1, and its key."""
    if _OPENSSL is None:
        pytest.skip("openssl is needed to make a self-signed certificate")
    folder = tmp_path_factory.mktemp("tls")
    cert, key = folder / "cert.pem", folder / "key.pem"
    subprocess.run(
        [_OPENSSL, "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
         "-keyout", str(key), "-out", str(cert), "-subj", "/CN=localhost",
         "-addext", "subjectAltName=DNS:localhost,IP:127.0.0.1"],
        check=True, capture_output=True,
    )
    return cert, key


class _MailServer:
    """A mail server on 127.0.0.1 that answers every command with "fine".

    Args:
        certificate: Its certificate and key.
        protocol: ``"smtp"`` or ``"imap"``.
        starttls: SMTP only: start in plain text and offer STARTTLS.
    """

    def __init__(self, certificate: tuple[Path, Path], protocol: str, starttls: bool) -> None:
        self.context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self.context.load_cert_chain(*certificate)
        self.protocol, self.starttls = protocol, starttls
        self.listener = socket.create_server(("127.0.0.1", 0))
        self.port = self.listener.getsockname()[1]
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self) -> None:
        while True:
            try:
                conn, _ = self.listener.accept()
            except OSError:
                return  # closed
            threading.Thread(target=self._talk, args=(conn,), daemon=True).start()

    def _talk(self, conn: socket.socket) -> None:
        try:
            if not self.starttls:
                conn = self.context.wrap_socket(conn, server_side=True)
            if self.protocol == "imap":
                self._imap(conn)
            else:
                self._smtp(conn)
        except (OSError, ssl.SSLError):
            pass  # the client refused the certificate
        finally:
            conn.close()

    def _smtp(self, conn: socket.socket) -> None:
        conn.sendall(b"220 localhost ready\r\n")
        lines = conn.makefile("rb")
        for line in lines:
            command = line[:4].upper()
            if command == b"EHLO":
                offer = b"250-STARTTLS\r\n" if self.starttls else b""
                conn.sendall(b"250-localhost\r\n" + offer + b"250 AUTH PLAIN LOGIN\r\n")
            elif command == b"STAR":
                conn.sendall(b"220 go ahead\r\n")
                conn = self.context.wrap_socket(conn, server_side=True)
                return self._smtp_in_tls(conn, conn.makefile("rb"))
            elif command == b"AUTH":
                conn.sendall(b"235 fine\r\n")
            elif command == b"QUIT":
                conn.sendall(b"221 bye\r\n")
                return None
            else:
                conn.sendall(b"250 fine\r\n")
        return None

    @staticmethod
    def _smtp_in_tls(conn: socket.socket, lines: Iterable[bytes]) -> None:
        for line in lines:
            command = line[:4].upper()
            if command == b"EHLO":
                conn.sendall(b"250-localhost\r\n250 AUTH PLAIN LOGIN\r\n")
            elif command == b"AUTH":
                conn.sendall(b"235 fine\r\n")
            elif command == b"QUIT":
                conn.sendall(b"221 bye\r\n")
                return
            else:
                conn.sendall(b"250 fine\r\n")

    @staticmethod
    def _imap(conn: socket.socket) -> None:
        conn.sendall(b"* OK ready\r\n")
        for line in conn.makefile("rb"):
            tag = line.split(b" ", 1)[0]
            conn.sendall(tag + b" NO not here\r\n")

    def close(self) -> None:
        """Stop taking connections."""
        self.listener.close()


@pytest.fixture
def server(certificate: tuple[Path, Path], request: pytest.FixtureRequest) -> Iterator[_MailServer]:
    """The mail server of the test's ``protocol`` and ``starttls`` parameters."""
    protocol, starttls = request.param
    running = _MailServer(certificate, protocol, starttls)
    yield running
    running.close()


def _smtp_config(port: int) -> dict:
    return {"smtp_host": "127.0.0.1", "smtp_port": port, "smtp_user": "info@firma-a.example",
            "smtp_password": "secret", "from_email": "info@firma-a.example"}


def _on_port_465_reach(monkeypatch: pytest.MonkeyPatch, port: int) -> None:
    """Send what the app opens on port 465 to the test server instead."""
    real = smtp_sender.smtplib.SMTP_SSL

    def opened(host: str, _port: int, **kwargs: object) -> object:
        return real(host, port, **kwargs)

    monkeypatch.setattr(smtp_sender.smtplib, "SMTP_SSL", opened)


def _says_the_certificate_is_untrusted(text: str) -> bool:
    before, after = tr(K.settings.untrusted_certificate, detail="\x00").split("\x00")
    return text.startswith(before) and text.endswith(after) and "CERTIFICATE_VERIFY_FAILED" in text


_STARTTLS, _IMPLICIT = ("smtp", True), ("smtp", False)


@pytest.mark.parametrize("server", [_STARTTLS, _IMPLICIT], indirect=True, ids=["starttls", "465"])
def test_a_campaign_sends_nothing_to_an_untrusted_server(server, monkeypatch):
    """The campaign pauses on this error (``_PAUSE_CAMPAIGN``), a follow-up run stops."""
    port = server.port
    if not server.starttls:
        _on_port_465_reach(monkeypatch, port)
        port = 465
    msg = MIMEMultipart()
    msg["From"], msg["To"], msg["Subject"] = "info@firma-a.example", "kunde@kunde.example", "Hallo"
    with pytest.raises(ssl.SSLCertVerificationError):
        smtp_sender.smtp_send(_smtp_config(port), msg)


@pytest.mark.parametrize("server", [_STARTTLS], indirect=True)
def test_the_test_server_works_with_a_trusted_certificate(server, certificate, monkeypatch):
    """Without this, the refusal above could be a server that never worked."""
    monkeypatch.setenv("SSL_CERT_FILE", str(certificate[0]))
    smtp_sender.verify_sender(_smtp_config(server.port))


@pytest.mark.parametrize("server", [_STARTTLS, _IMPLICIT], indirect=True, ids=["starttls", "465"])
def test_the_connection_test_says_the_certificate_is_untrusted(server, monkeypatch):
    port = server.port
    if not server.starttls:
        _on_port_465_reach(monkeypatch, port)
        port = 465
    result = probe_smtp(_smtp_config(port))
    assert not result.ok and _says_the_certificate_is_untrusted(result.error), result.error


@pytest.mark.parametrize("server", [("imap", False)], indirect=True)
def test_the_reply_mailbox_test_says_the_certificate_is_untrusted(server):
    account = MailboxAccount(host="127.0.0.1", port=server.port, user="info@firma-a.example",
                             password="secret", own=frozenset(), source="firm")
    result = probe_imap(account)
    assert not result.ok and _says_the_certificate_is_untrusted(result.error), result.error


@pytest.mark.parametrize("server", [_STARTTLS], indirect=True)
def test_the_diagnosis_script_refuses_an_untrusted_server(server):
    import diagnose_smtp

    with pytest.raises(ssl.SSLCertVerificationError):
        diagnose_smtp.connect("127.0.0.1", server.port, verbose=False)


# --------------------------------------------------------------------------- #
# A server that stops offering STARTTLS or AUTH in the middle of a campaign
# --------------------------------------------------------------------------- #

from test.test_live_safety_switches import _campaign, _on_message, _run, app  # noqa: E402, F401


class _StopsOffering(_MailServer):
    """Offers STARTTLS and AUTH to the first session only, or the other one throughout.

    Args:
        certificate: Its certificate and key.
        what: ``"STARTTLS"`` or ``"AUTH"``: what it stops offering.
    """

    def __init__(self, certificate: tuple[Path, Path], what: str) -> None:
        self.what, self.sessions, self.delivered = what, 0, []
        super().__init__(certificate, "smtp", starttls=True)

    def _smtp(self, conn: socket.socket) -> None:
        self.sessions += 1
        first, tls, recipient = self.sessions == 1, False, b""
        conn.sendall(b"220 localhost ready\r\n")
        lines = conn.makefile("rb")
        while line := lines.readline():  # read anew: STARTTLS replaces *lines*
            command = line[:4].upper()
            if command == b"EHLO":
                offer = b"250-STARTTLS\r\n" if not tls and (first or self.what != "STARTTLS") \
                    else b""
                offer += b"250-AUTH PLAIN LOGIN\r\n" if tls and (first or self.what != "AUTH") \
                    else b""
                conn.sendall(b"250-localhost\r\n" + offer + b"250 SIZE 1000000\r\n")
            elif command == b"STAR":
                conn.sendall(b"220 go ahead\r\n")
                conn, tls = self.context.wrap_socket(conn, server_side=True), True
                lines = conn.makefile("rb")
            elif command == b"AUTH":
                conn.sendall(b"235 fine\r\n")
            elif command == b"RCPT":
                recipient = line.split(b"<")[1].split(b">")[0]
                conn.sendall(b"250 fine\r\n")
            elif command == b"DATA":
                conn.sendall(b"354 go ahead\r\n")
                while lines.readline() not in (b".\r\n", b""):
                    pass
                self.delivered.append(recipient.decode())
                conn.sendall(b"250 queued\r\n")
            elif command == b"QUIT":
                conn.sendall(b"221 bye\r\n")
                return
            else:
                conn.sendall(b"250 fine\r\n")


@pytest.mark.parametrize("what", ["STARTTLS", "AUTH"])
def test_a_server_that_stops_offering_starttls_or_auth_pauses_the_campaign(
    app, certificate, monkeypatch, what  # noqa: F811 - the fixture imported above
):
    """Each remaining firm used to be filed failed after one attempt."""
    import shared.mail_sender as mail_sender

    monkeypatch.setenv("SSL_CERT_FILE", str(certificate[0]))
    server = _StopsOffering(certificate, what)
    monkeypatch.setattr(mail_sender, "send_with_backoff",
                        lambda smtp, msg, **_kwargs: smtp_sender.smtp_send(smtp, msg))
    worker = _campaign(app, [1, 2, 3])
    worker.smtp_config = {**worker.smtp_config, "smtp_host": "127.0.0.1",
                          "smtp_port": server.port, "smtp_user": "we@sender.example",
                          "smtp_password": "pw"}
    worker.sleep_interruptible = lambda _seconds: None
    error = (f"{'STARTTLS' if what == 'STARTTLS' else 'SMTP AUTH'} extension not supported "
             "by server.")
    paused = tr(K.campaign.paused_no_tls_or_auth, detail=error)
    shown = _on_message(worker, paused, worker.stop)
    rows: list[dict] = []
    assert _run(app, worker, rows) == (1, 0)
    assert paused in shown and server.delivered == ["kunde1@customer.example"]
    assert [row["company_id"] for row in rows] == [1]  # the others stay sendable
    server.close()
