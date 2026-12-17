#!/usr/bin/env python3
"""Amazon SES as a sending backend — what must hold for it to be a drop-in.

Five things are pinned here, in this order of importance:

1. The Silent BCC address never reaches the firm. ``msg.as_bytes()`` keeps the
   Bcc header where ``smtplib.send_message`` deletes it, so handing the raw
   message to an API verbatim would print the customer's monitoring address in
   every letter.
2. Every AWS failure arrives upstairs as the smtplib exception type that makes
   ``is_transient_send_error`` reach the right verdict. If that mapping drifts,
   a permanent rejection is retried three times or a throttle is recorded as a
   dead firm.
3. The wire bytes use CRLF. With bare LF the quoted-printable soft breaks this
   app deliberately produces are malformed.
4. An address listed under two headers is sent — and billed — once.
5. botocore does not retry on its own, because SendEmail is not idempotent and
   a silent re-POST puts a second copy of the letter in the firm's inbox.

Run:
    python -m pytest test/test_ses_sender.py -v
"""

import os
import smtplib
import socket
import ssl
import sys
import threading
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest
import urllib3

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from botocore.exceptions import (  # noqa: E402
    ClientError,
    ConnectionClosedError,
    ConnectTimeoutError,
    EndpointConnectionError,
    HTTPClientError,
    NoCredentialsError,
    NoRegionError,
    ProxyConnectionError,
    ReadTimeoutError,
    SSLError,
)

import shared.ses_sender as ses  # noqa: E402
from shared.delivery_outcome import DeliveryUnknownError  # noqa: E402
from shared.smtp_sender import NoRecipientsError, SenderRejectedError  # noqa: E402
from workers.email_worker import is_transient_send_error  # noqa: E402

SENDER = "mara.beispiel@muster-beratung.example"
MONITOR = "monitor@mxmuster.de"


def _config(**overrides) -> dict:
    """The worker-facing send config, SES flavour."""
    config = {
        "from_email": SENDER,
        "from_name": "Mara Beispiel",
        "aws_region": "eu-central-1",
        "aws_access_key_id": "AKIAEXAMPLE",
        "aws_secret_access_key": "secret",
        "aws_configuration_set": "",
    }
    config.update(overrides)
    return config


def _message(to: str = "firma@example.de", bcc: str = MONITOR) -> MIMEMultipart:
    """A message shaped like the ones EmailWorker._build_mime produces."""
    msg = MIMEMultipart("alternative")
    msg["From"] = f"Mara Beispiel <{SENDER}>"
    msg["To"] = to
    msg["Subject"] = "Zusammenarbeit"
    if bcc:
        # The workers spell it in capitals; the header match is case-insensitive.
        msg["BCC"] = bcc
    msg.attach(MIMEText("Mit freundlichen Grüßen", "plain", "utf-8"))
    msg.attach(MIMEText("<p>Mit freundlichen Grüßen</p>", "html", "utf-8"))
    return msg


class _FakeClient:
    """Records the request, or raises what the test asked for."""

    def __init__(self, raises=None, message_id="0100019abc-ses-id"):
        self.raises = raises
        self.message_id = message_id
        self.request = None
        self.account_calls = 0
        self.identity_calls = []

    def send_email(self, **request):
        self.request = request
        if self.raises is not None:
            raise self.raises
        return {"MessageId": self.message_id}


@pytest.fixture
def fake_client(monkeypatch):
    """Install a fake SES client and hand the test the factory."""
    holder = SimpleNamespace(client=None)

    def _install(**kwargs):
        holder.client = _FakeClient(**kwargs)
        monkeypatch.setattr(ses, "_build_client", lambda config: holder.client)
        return holder.client

    return _install


def _client_error(code: str, message: str = "", status: int = 400) -> ClientError:
    return ClientError(
        {
            "Error": {"Code": code, "Message": message or code},
            "ResponseMetadata": {"HTTPStatusCode": status},
        },
        "SendEmail",
    )


# ============================================================================
# 1. The Silent BCC must not leave the building
# ============================================================================

def test_the_bcc_header_is_stripped_from_the_bytes_sent_to_ses(fake_client):
    """The firm must not see the customer's monitoring address.

    smtplib removed this header for us; an API call does not, and nothing in
    the message assembly knows the difference.
    """
    client = fake_client()
    ses.ses_send(_config(), _message())

    raw = client.request["Content"]["Raw"]["Data"]
    assert b"monitor@mxmuster.de" not in raw
    assert b"Bcc" not in raw and b"BCC" not in raw


def test_the_bcc_recipient_is_still_delivered_to_via_the_envelope(fake_client):
    """Stripping the header must not stop the copy being sent."""
    client = fake_client()
    ses.ses_send(_config(), _message())

    destination = client.request["Destination"]
    assert destination["ToAddresses"] == ["firma@example.de"]
    assert destination["BccAddresses"] == [MONITOR]


def test_an_address_in_two_headers_is_sent_once(fake_client):
    """In test mode the recipient IS the Silent BCC.

    Listed under both To and Bcc it would be delivered twice and, since SES
    bills per recipient, counted twice against the 24-hour quota.
    """
    client = fake_client()
    ses.ses_send(_config(), _message(to=MONITOR, bcc=MONITOR))

    destination = client.request["Destination"]
    assert destination["ToAddresses"] == [MONITOR]
    assert destination["BccAddresses"] == []


# ============================================================================
# 2. Byte fidelity
# ============================================================================

def test_the_raw_message_uses_crlf_line_endings(fake_client):
    """RFC 5322 requires CRLF; msg.as_bytes() emits bare LF."""
    client = fake_client()
    ses.ses_send(_config(), _message())

    raw = client.request["Content"]["Raw"]["Data"]
    assert raw.count(b"\r\n") > 0
    assert raw.replace(b"\r\n", b"").count(b"\n") == 0


def test_sending_does_not_mutate_the_caller_s_message(fake_client):
    """A retry re-sends the same object, so delivery must leave it alone."""
    fake_client()
    msg = _message()
    ses.ses_send(_config(), msg)

    assert msg["BCC"] == MONITOR


def test_the_envelope_sender_is_the_bare_address(fake_client):
    """The display name belongs in the From header, once.

    Passing formataddr() as FromEmailAddress too would put a non-ASCII display
    name through a second, differently encoded path.
    """
    client = fake_client()
    ses.ses_send(_config(), _message())

    assert client.request["FromEmailAddress"] == SENDER


# ============================================================================
# 3. Request shape
# ============================================================================

def test_the_configuration_set_is_omitted_when_unset(fake_client):
    """SES rejects an empty ConfigurationSetName rather than ignoring it."""
    client = fake_client()
    ses.ses_send(_config(), _message())

    assert "ConfigurationSetName" not in client.request


def test_the_configuration_set_is_passed_when_set(fake_client):
    client = fake_client()
    ses.ses_send(_config(aws_configuration_set="lcp-campaigns"), _message())

    assert client.request["ConfigurationSetName"] == "lcp-campaigns"


def test_the_ses_message_id_is_returned(fake_client):
    """SES overwrites our Message-ID, so its own id is the only key its
    bounce and complaint events carry."""
    fake_client(message_id="0100019deadbeef")

    assert ses.ses_send(_config(), _message()) == "0100019deadbeef"


def test_a_message_with_no_recipient_is_refused_before_the_api_is_called(fake_client):
    client = fake_client()
    msg = _message(to="", bcc="")
    del msg["To"]

    with pytest.raises(NoRecipientsError):
        ses.ses_send(_config(), msg)
    assert client.request is None


def test_an_oversized_message_names_itself(fake_client):
    """A 40 MB limit hit through the API comes back as a generic bad request."""
    client = fake_client()
    msg = _message()
    msg.attach(MIMEText("x" * (ses.MAX_RAW_BYTES + 1), "plain", "utf-8"))

    with pytest.raises(smtplib.SMTPNotSupportedError, match="over the"):
        ses.ses_send(_config(), msg)
    assert client.request is None


@pytest.mark.parametrize("missing", ["aws_region", "aws_access_key_id", "aws_secret_access_key"])
def test_incomplete_credentials_are_a_permanent_configuration_error(missing):
    """Reported by the campaign preflight, not once per firm."""
    with pytest.raises(smtplib.SMTPNotSupportedError, match=missing):
        ses._build_client(_config(**{missing: ""}))

    # And permanent, so _send_with_retries does not spend 90 s on it.
    try:
        ses._build_client(_config(**{missing: ""}))
    except Exception as exc:
        assert is_transient_send_error(exc) is False


def test_botocore_does_not_retry_on_its_own():
    """SendEmail is not idempotent: a silent re-POST after a read timeout puts
    a second copy of the letter in the firm's inbox. Retrying is
    EmailWorker._send_with_retries' job."""
    client = ses._build_client(_config())

    # botocore normalises max_attempts=0 (zero retries) into this form.
    assert client.meta.config.retries["total_max_attempts"] == 1


# ============================================================================
# 4. The translation table — the load-bearing part
# ============================================================================

#: (what AWS raised, expected smtplib type, expected transient verdict)
_TRANSLATIONS = [
    ("AccountSuspendedException", smtplib.SMTPAuthenticationError, False),
    ("SendingPausedException", smtplib.SMTPAuthenticationError, False),
    ("InvalidClientTokenId", smtplib.SMTPAuthenticationError, False),
    ("SignatureDoesNotMatch", smtplib.SMTPAuthenticationError, False),
    ("UnrecognizedClientException", smtplib.SMTPAuthenticationError, False),
    ("AccessDeniedException", smtplib.SMTPAuthenticationError, False),
    ("ExpiredTokenException", smtplib.SMTPAuthenticationError, False),
    ("LimitExceededException", ses.SendingQuotaExhausted, False),
    ("MailFromDomainNotVerifiedException", SenderRejectedError, False),
    ("NotFoundException", SenderRejectedError, False),
    ("BadRequestException", smtplib.SMTPNotSupportedError, False),
    ("TooManyRequestsException", smtplib.SMTPResponseException, True),
    ("InternalServiceErrorException", DeliveryUnknownError, False),
]


@pytest.mark.parametrize("code,expected_type,transient", _TRANSLATIONS)
def test_each_ses_error_maps_to_the_type_that_classifies_correctly(
    code, expected_type, transient, fake_client
):
    """One row of the table: the class AND the verdict it then gets.

    Asserting only the class would let a mapping pass that is right about the
    type and wrong about the retry behaviour, which is the part that costs
    either a wrong "sent" or 90 wasted seconds per firm.
    """
    fake_client(raises=_client_error(code))

    with pytest.raises(expected_type) as raised:
        ses.ses_send(_config(), _message())
    assert is_transient_send_error(raised.value) is transient


def test_an_unverified_sender_is_reported_as_a_sender_problem(fake_client):
    """The commonest SES rejection arrives as a plain MessageRejected.

    Routed to SenderRejectedError it gets the "server will not accept this
    sender" wording the Settings dialog already has, instead of being shown as
    an unexplained refusal of the message.
    """
    fake_client(
        raises=_client_error(
            "MessageRejected",
            "Email address is not verified. The following identities failed "
            "the check in region EU-CENTRAL-1: mara.beispiel@muster-beratung.example",
        )
    )

    with pytest.raises(SenderRejectedError, match="not verified"):
        ses.ses_send(_config(), _message())


def test_a_message_rejected_for_another_reason_is_not_a_sender_problem(fake_client):
    fake_client(raises=_client_error("MessageRejected", "Message contains a virus"))

    with pytest.raises(smtplib.SMTPSenderRefused) as raised:
        ses.ses_send(_config(), _message())
    assert raised.value.sender == SENDER
    assert is_transient_send_error(raised.value) is False


def test_a_server_side_fault_does_not_say_whether_the_mail_was_taken(fake_client):
    fake_client(raises=_client_error("ServiceUnavailable", status=503))

    with pytest.raises(DeliveryUnknownError) as raised:
        ses.ses_send(_config(), _message())
    assert is_transient_send_error(raised.value) is False


def test_an_unknown_client_error_is_not_retried(fake_client):
    """An unrecognised 4xx will be refused identically next time."""
    fake_client(raises=_client_error("SomethingNewFromAws", status=400))

    with pytest.raises(smtplib.SMTPResponseException) as raised:
        ses.ses_send(_config(), _message())
    assert is_transient_send_error(raised.value) is False


_ENDPOINT = "https://email.eu-central-1.amazonaws.com"


@pytest.mark.parametrize("exc", [
    EndpointConnectionError(endpoint_url=_ENDPOINT),
    ConnectTimeoutError(endpoint_url=_ENDPOINT),
])
def test_a_connection_never_made_may_be_tried_again(exc, fake_client):
    fake_client(raises=exc)

    with pytest.raises(Exception) as raised:  # noqa: B017 - the verdict is what counts
        ses.ses_send(_config(), _message())
    assert is_transient_send_error(raised.value) is True


@pytest.mark.parametrize("exc", [
    ReadTimeoutError(endpoint_url=_ENDPOINT),
    ConnectionClosedError(endpoint_url=_ENDPOINT),
    SSLError(endpoint_url=_ENDPOINT, error="EOF"),
    HTTPClientError(error="broken"),
    ProxyConnectionError(proxy_url="http://proxy.example"),
])
def test_a_request_that_broke_under_way_is_never_repeated(exc, fake_client):
    """The firm may have the mail: this used to send it up to three times."""
    fake_client(raises=exc)

    with pytest.raises(DeliveryUnknownError) as raised:
        ses.ses_send(_config(), _message())
    assert is_transient_send_error(raised.value) is False


def test_a_mail_that_broke_off_behind_a_proxy_is_never_repeated(monkeypatch):
    """Real boto3: it reports a request that was delivered as "failed to connect to proxy"."""
    posts = []

    class Proxy(BaseHTTPRequestHandler):
        """Answers the question about the rate; takes the mail and hangs up."""

        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"{}")

        def do_POST(self):
            posts.append(self.rfile.read(int(self.headers["Content-Length"])))
            self.close_connection = True

        def log_message(self, *_args):
            """Keep the test output clean."""

    server = ThreadingHTTPServer(("127.0.0.1", 0), Proxy)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    for name in ("NO_PROXY", "no_proxy", "http_proxy"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HTTP_PROXY", f"http://127.0.0.1:{server.server_port}")
    monkeypatch.setenv("AWS_ENDPOINT_URL", "http://ses.example")
    try:
        with pytest.raises(DeliveryUnknownError) as raised:
            ses.ses_send(_config(), _message())
    finally:
        server.shutdown()
        server.server_close()
    assert isinstance(raised.value.__cause__, ProxyConnectionError)
    assert len(posts) == 1


def _refusing_proxy(status: bytes) -> int:
    """A proxy that answers every request, CONNECT included, with *status*."""
    listener = socket.create_server(("127.0.0.1", 0))

    def answer() -> None:
        while True:
            try:
                client, _ = listener.accept()
            except OSError:
                return
            client.recv(65536)
            client.sendall(b"HTTP/1.1 " + status + b"\r\nContent-Length: 0\r\n\r\n")
            client.close()

    threading.Thread(target=answer, daemon=True).start()
    return listener.getsockname()[1]


def _closed_port() -> int:
    listener = socket.create_server(("127.0.0.1", 0))
    port = listener.getsockname()[1]
    listener.close()
    return port


@pytest.mark.parametrize("proxy_port", [
    _closed_port,
    lambda: _refusing_proxy(b"407 Proxy Authentication Required"),
    lambda: _refusing_proxy(b"403 Forbidden"),
], ids=["port closed", "407", "403"])
def test_a_proxy_that_passed_nothing_on_means_nothing_was_sent(monkeypatch, proxy_port):
    """Real boto3: the firm used to be filed "may have arrived", for every profile."""
    for name in ("NO_PROXY", "no_proxy", "http_proxy", "https_proxy"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HTTPS_PROXY", f"http://127.0.0.1:{proxy_port()}")
    monkeypatch.setenv("AWS_ENDPOINT_URL", "https://ses.example")
    with pytest.raises(Exception) as raised:  # noqa: B017 - the verdict is what counts
        ses.ses_send(_config(), _message())
    assert not isinstance(raised.value, DeliveryUnknownError)
    assert isinstance(raised.value.__cause__, ProxyConnectionError)
    assert is_transient_send_error(raised.value) is True


def test_a_proxy_that_did_not_answer_the_connect_in_time_means_nothing_was_sent(monkeypatch):
    """Real boto3: a timed-out connect to the proxy was filed "may have arrived"."""
    import urllib3.util.connection

    def timed_out(*_args: object, **_kwargs: object) -> socket.socket:
        raise TimeoutError("timed out")

    for name in ("NO_PROXY", "no_proxy", "http_proxy", "https_proxy"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.example:3128")
    monkeypatch.setenv("AWS_ENDPOINT_URL", "https://ses.example")
    monkeypatch.setattr(urllib3.util.connection, "create_connection", timed_out)
    with pytest.raises(Exception) as raised:  # noqa: B017 - the verdict is what counts
        ses.ses_send(_config(), _message())
    assert not isinstance(raised.value, DeliveryUnknownError)
    assert isinstance(raised.value.__cause__, ProxyConnectionError)
    assert is_transient_send_error(raised.value) is True


@pytest.mark.parametrize("wrapper", [
    SSLError(endpoint_url=_ENDPOINT, error="certificate verify failed"),
    ProxyConnectionError(proxy_url="https://proxy.example"),
])
def test_an_untrusted_certificate_means_nothing_was_sent(wrapper, fake_client):
    """The chain real boto3 raises; the error is about the PC, not about the firm."""
    wrapper.__context__ = urllib3.exceptions.SSLError()
    wrapper.__context__.__context__ = ssl.SSLCertVerificationError(1, "self-signed certificate")
    fake_client(raises=wrapper)

    with pytest.raises(ssl.SSLCertVerificationError, match="self-signed certificate"):
        ses.ses_send(_config(), _message())


def test_absent_credentials_are_an_authentication_failure(fake_client):
    """Which is the one exception EmailWorker turns into a campaign pause."""
    fake_client(raises=NoCredentialsError())

    with pytest.raises(smtplib.SMTPAuthenticationError):
        ses.ses_send(_config(), _message())


def test_a_missing_region_is_permanent(fake_client):
    fake_client(raises=NoRegionError())

    with pytest.raises(smtplib.SMTPNotSupportedError) as raised:
        ses.ses_send(_config(), _message())
    assert is_transient_send_error(raised.value) is False


def test_an_unrecognised_exception_leaves_the_outcome_open(fake_client):
    """An answer botocore cannot read is one: the mail was accepted."""
    boom = RuntimeError("something nobody mapped")
    fake_client(raises=boom)

    with pytest.raises(DeliveryUnknownError, match="nobody mapped") as raised:
        ses.ses_send(_config(), _message())
    assert raised.value.__cause__ is boom


# ============================================================================
# 5. Preflight
# ============================================================================

class _VerifyClient:
    """A fake SES control plane: which identities exist, and account state."""

    def __init__(self, identities: dict, configuration_sets=(), **account):
        self.identities = identities
        self.configuration_sets = set(configuration_sets)
        self.configuration_sets_asked = []
        self.account = {
            "SendingEnabled": True,
            "ProductionAccessEnabled": True,
            "EnforcementStatus": "HEALTHY",
            "SendQuota": {
                "Max24HourSend": 50000,
                "SentLast24Hours": 12,
                "MaxSendRate": 14,
            },
        }
        self.account.update(account)

    def get_account(self):
        return self.account

    def get_email_identity(self, EmailIdentity):  # noqa: N803 — boto3's own name
        if EmailIdentity not in self.identities:
            raise _client_error("NotFoundException", status=404)
        return {"VerifiedForSendingStatus": self.identities[EmailIdentity]}

    def get_configuration_set(self, ConfigurationSetName):  # noqa: N803
        self.configuration_sets_asked.append(ConfigurationSetName)
        if ConfigurationSetName not in self.configuration_sets:
            raise _client_error("NotFoundException", status=404)
        return {"ConfigurationSetName": ConfigurationSetName}


@pytest.fixture
def verify_client(monkeypatch):
    def _install(identities, configuration_sets=(), **account):
        client = _VerifyClient(identities, configuration_sets, **account)
        monkeypatch.setattr(ses, "_build_client", lambda config: client)
        return client

    return _install


def test_a_verified_domain_covers_every_address_on_it(verify_client):
    """This customer verifies 86 domains, never the individual addresses."""
    verify_client({"muster-beratung.example": True})

    ses.verify_ses(_config())  # must not raise


def test_an_unverified_domain_is_refused_before_the_campaign_starts(verify_client):
    """Otherwise each firm discovers it after a full AI generation and PDF
    build — the "Sent 0 / Failed 6 in 4.2 minutes" shape."""
    verify_client({})

    with pytest.raises(SenderRejectedError, match="verified SES identity"):
        ses.verify_ses(_config())


def test_a_pending_address_does_not_hide_a_verified_domain(verify_client):
    """Both rungs are tried before giving up.

    An address added as its own identity and still waiting for DKIM does not
    stop the verified domain underneath it from covering that same address —
    SES accepts the send. Stopping at the first unverified rung refused it,
    and with five EMAIL_ADDRESS identities alongside nine domains on this
    account the shape is reachable rather than theoretical.
    """
    verify_client({
        SENDER: False,                          # the address itself, still pending
        "muster-beratung.example": True,     # its domain, verified
    })

    ses.verify_ses(_config())  # must not raise


def test_both_rungs_pending_is_still_a_refusal(verify_client):
    """The fix must not turn "nothing is verified" into a pass."""
    verify_client({SENDER: False, "muster-beratung.example": False})

    with pytest.raises(SenderRejectedError, match="not verified yet"):
        ses.verify_ses(_config())


def test_build_client_stays_patchable_through_the_module_global(monkeypatch):
    """`build_client` is a wrapper, not an alias.

    Five tests monkeypatch `_build_client` by name; an alias bound at import
    would bypass all of them and try a real AWS connection from the suite.
    """
    monkeypatch.setattr(ses, "_build_client", lambda config: "sentinel")

    assert ses.build_client(_config()) == "sentinel"


def test_a_pending_dkim_verification_says_so(verify_client):
    """Distinct from "not an identity at all": the fix is DNS propagation,
    not adding the domain."""
    verify_client({"muster-beratung.example": False})

    with pytest.raises(SenderRejectedError, match="not verified yet"):
        ses.verify_ses(_config())


def test_the_sandbox_blocks_a_campaign_to_arbitrary_firms(verify_client):
    verify_client(
        {"muster-beratung.example": True}, ProductionAccessEnabled=False
    )

    with pytest.raises(SenderRejectedError, match="sandbox"):
        ses.verify_ses(_config())


def test_the_sandbox_allows_a_test_run_to_a_verified_recipient(verify_client):
    """Which is how test mode stays usable before production access arrives."""
    verify_client(
        {"muster-beratung.example": True, "tester@mxmuster.de": True},
        ProductionAccessEnabled=False,
    )

    ses.verify_ses(_config(), probe_recipient="tester@mxmuster.de")


def test_the_sandbox_refuses_a_test_run_to_an_unverified_recipient(verify_client):
    verify_client(
        {"muster-beratung.example": True}, ProductionAccessEnabled=False
    )

    with pytest.raises(SenderRejectedError, match="not a verified identity"):
        ses.verify_ses(_config(), probe_recipient="stranger@example.com")


def test_a_paused_account_is_refused(verify_client):
    verify_client({"muster-beratung.example": True}, SendingEnabled=False)

    with pytest.raises(SenderRejectedError, match="sending disabled"):
        ses.verify_ses(_config())


def test_an_account_paused_by_aws_is_refused(verify_client):
    verify_client(
        {"muster-beratung.example": True}, EnforcementStatus="SHUTDOWN"
    )

    with pytest.raises(SenderRejectedError, match="SHUTDOWN"):
        ses.verify_ses(_config())


def test_an_account_under_review_may_still_start_a_campaign(verify_client):
    """AWS accepts mail during a review, which can last days."""
    verify_client(
        {"muster-beratung.example": True}, EnforcementStatus="PROBATION"
    )

    ses.verify_ses(_config())


def test_a_profile_without_a_from_address_is_refused(verify_client):
    verify_client({})

    with pytest.raises(SenderRejectedError, match="no usable From address"):
        ses.verify_ses(_config(from_email=""))


def test_a_configuration_set_that_does_not_exist_is_caught_before_the_campaign(
    verify_client,
):
    """Otherwise it fails EVERY send with NotFoundException and nothing above
    would have asked: the identity check passes, the campaign starts, and all
    ~500 firms fail one at a time."""
    verify_client({"muster-beratung.example": True})

    with pytest.raises(SenderRejectedError, match="configuration set"):
        ses.verify_ses(_config(aws_configuration_set="typo-set"))


def test_an_existing_configuration_set_passes(verify_client):
    client = verify_client({"muster-beratung.example": True},
                           configuration_sets=("lcp-campaigns",))

    ses.verify_ses(_config(aws_configuration_set="lcp-campaigns"))

    assert client.configuration_sets_asked == ["lcp-campaigns"]


def test_an_empty_configuration_set_field_costs_no_call(verify_client):
    """The normal case: the field is blank and SES is never asked about it."""
    client = verify_client({"muster-beratung.example": True})

    ses.verify_ses(_config())

    assert client.configuration_sets_asked == []
