"""SES under a low delay: one client, one rate, and the two limits kept apart."""

from __future__ import annotations

import os
import sys
import threading
from email.mime.text import MIMEText

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import pytest  # noqa: E402
from botocore.exceptions import ClientError  # noqa: E402

from shared import mail_sender, ses_sender  # noqa: E402
from workers.email_worker import is_transient_send_error  # noqa: E402

_SES_CONFIG = {
    "backend": "ses_api",
    "from_email": "max@example.de",
    "aws_region": "us-west-2",
    "aws_access_key_id": "key",
    "aws_secret_access_key": "secret",
}


def _message(bcc: str | None = None) -> MIMEText:
    msg = MIMEText("body")
    msg["From"] = "max@example.de"
    msg["To"] = "firma@example.com"
    msg["Subject"] = "s"
    if bcc:
        msg["Bcc"] = bcc
    return msg


def _client_error(code: str, message: str = "", status: int = 400) -> ClientError:
    return ClientError(
        {
            "Error": {"Code": code, "Message": message},
            "ResponseMetadata": {"HTTPStatusCode": status},
        },
        "SendEmail",
    )


class _Client:
    """SESv2 client with a settable rate and refusals."""

    def __init__(self, rate: float = 0, refusals: list | None = None) -> None:
        self.rate = rate
        self.refusals = list(refusals or [])
        self.sent = 0
        self.account_calls = 0

    def get_account(self) -> dict:
        self.account_calls += 1
        return {"SendQuota": {"MaxSendRate": self.rate}}

    def send_email(self, **_request) -> dict:
        if self.refusals:
            raise self.refusals.pop(0)
        self.sent += 1
        return {"MessageId": f"id-{self.sent}"}


def _install(monkeypatch, client: _Client) -> list:
    """Serve *client*; return the list counting how often one was built."""
    built: list = []

    def build(_config):
        built.append(1)
        return client

    monkeypatch.setattr(ses_sender, "_build_client", build)
    return built


# ============================================================================
# The two limits, whatever code they arrive under
# ============================================================================


@pytest.mark.parametrize(
    "code", ["ThrottlingException", "TooManyRequestsException", "LimitExceededException"]
)
@pytest.mark.parametrize(
    ("text", "expected", "transient"),
    [
        ("Daily message quota exceeded.", ses_sender.SendingQuotaExhausted, False),
        ("Maximum sending rate exceeded.", ses_sender.SendRateExceeded, True),
    ],
)
def test_the_text_decides_which_limit_it_was(code, text, expected, transient):
    """A rate refusal must not pause a campaign for up to a day, nor the reverse."""
    translated = ses_sender._translate(_client_error(code, text), "max@example.de")

    assert isinstance(translated, expected)
    assert is_transient_send_error(translated) is transient


@pytest.mark.parametrize("status", [400, 429])
def test_a_throttle_without_either_text_is_a_rate_refusal(status):
    translated = ses_sender._translate(
        _client_error("ThrottlingException", "Rate exceeded", status), "max@example.de"
    )

    assert isinstance(translated, ses_sender.SendRateExceeded)


# ============================================================================
# One client
# ============================================================================


def test_one_client_serves_every_send(monkeypatch):
    built = _install(monkeypatch, _Client())

    for _ in range(3):
        ses_sender.ses_send(_SES_CONFIG, _message())

    assert len(built) == 1


def test_other_credentials_get_their_own_client(monkeypatch):
    built = _install(monkeypatch, _Client())

    ses_sender.ses_send(_SES_CONFIG, _message())
    ses_sender.ses_send({**_SES_CONFIG, "aws_access_key_id": "other"}, _message())

    assert len(built) == 2


# ============================================================================
# One rate
# ============================================================================


def test_the_gate_counts_recipients_not_messages():
    gate = ses_sender._SendRateGate()
    gate.set_rate(1 / ses_sender._RATE_SAFETY_FACTOR)  # effectively 1 per second

    assert gate.reserve(2) == 0.0
    assert gate.reserve(1) == pytest.approx(2.0, abs=0.05)


def test_the_gate_is_shared_between_threads(monkeypatch):
    """Ten campaigns at one mail a second are ten mails a second.

    The clock is frozen so the result does not depend on how fast the threads
    start: every thread must get its own slot, 1/rate apart, none booked twice.
    """
    gate = ses_sender._SendRateGate()
    gate.set_rate(100 / ses_sender._RATE_SAFETY_FACTOR)
    monkeypatch.setattr(ses_sender.time, "monotonic", lambda: 1000.0)
    waits: list = []
    lock = threading.Lock()

    def worker() -> None:
        wait = gate.reserve(1)
        with lock:
            waits.append(wait)

    threads = [threading.Thread(target=worker) for _ in range(20)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert sorted(waits) == pytest.approx([slot * 0.01 for slot in range(20)])


def test_an_unknown_rate_does_not_hold_a_send():
    assert ses_sender._SendRateGate().reserve(5) == 0.0


def test_the_rate_is_read_once_per_refresh(monkeypatch):
    client = _Client(rate=1000)
    _install(monkeypatch, client)

    for _ in range(3):
        ses_sender.ses_send(_SES_CONFIG, _message())

    assert client.account_calls == 1


def test_a_rate_that_cannot_be_read_costs_no_mail(monkeypatch):
    client = _Client()
    client.get_account = lambda: (_ for _ in ()).throw(RuntimeError("no"))
    _install(monkeypatch, client)

    assert ses_sender.ses_send(_SES_CONFIG, _message()) == "id-1"


def test_the_bcc_copy_is_paced_as_a_recipient(monkeypatch):
    client = _Client(rate=1000)
    _install(monkeypatch, client)
    reserved: list = []
    gate = ses_sender._rate_gate
    original = gate.reserve

    def spy(recipients: int) -> float:
        reserved.append(recipients)
        return original(recipients)

    monkeypatch.setattr(gate, "reserve", spy)

    ses_sender.ses_send(_SES_CONFIG, _message(bcc="copy@example.de"))

    assert reserved == [2]


# ============================================================================
# Backoff
# ============================================================================


@pytest.fixture
def no_real_wait(monkeypatch):
    """Let the backoff run without its seconds."""
    clock = {"now": 0.0}

    def sleep(seconds: float) -> None:
        clock["now"] += max(seconds, 0.001)

    monkeypatch.setattr(mail_sender.time, "sleep", sleep)
    monkeypatch.setattr(mail_sender.time, "monotonic", lambda: clock["now"])


def _rate_refusal() -> ClientError:
    return _client_error("ThrottlingException", "Maximum sending rate exceeded.")


def test_backoff_delivers_after_a_rate_refusal(monkeypatch, no_real_wait):
    client = _Client(refusals=[_rate_refusal(), _rate_refusal()])
    _install(monkeypatch, client)

    assert mail_sender.send_with_backoff(_SES_CONFIG, _message()) == "id-1"
    assert client.sent == 1


def test_backoff_gives_up_eventually(monkeypatch, no_real_wait):
    attempts = len(mail_sender._RATE_BACKOFF_SECONDS) + 1
    client = _Client(refusals=[_rate_refusal() for _ in range(attempts)])
    _install(monkeypatch, client)

    with pytest.raises(ses_sender.SendRateExceeded):
        mail_sender.send_with_backoff(_SES_CONFIG, _message())
    assert client.refusals == []


@pytest.mark.parametrize(
    "refusal",
    [
        _client_error("MessageRejected", "Illegal address"),
        _client_error("ThrottlingException", "Daily message quota exceeded."),
    ],
)
def test_backoff_does_not_repeat_anything_else(monkeypatch, no_real_wait, refusal):
    client = _Client(refusals=[refusal, refusal])
    _install(monkeypatch, client)

    with pytest.raises(Exception):  # noqa: B017 - the type is ses_sender's business
        mail_sender.send_with_backoff(_SES_CONFIG, _message())
    assert len(client.refusals) == 1


def test_backoff_stops_when_the_run_is_stopped(monkeypatch, no_real_wait):
    client = _Client(refusals=[_rate_refusal(), _rate_refusal()])
    _install(monkeypatch, client)

    with pytest.raises(ses_sender.SendRateExceeded):
        mail_sender.send_with_backoff(
            _SES_CONFIG, _message(), is_stopped=lambda: True
        )
    assert len(client.refusals) == 1


def test_backoff_notices_a_stop_at_the_very_end_of_the_wait(monkeypatch, no_real_wait):
    client = _Client(refusals=[_rate_refusal()])
    _install(monkeypatch, client)

    with pytest.raises(ses_sender.SendRateExceeded):
        mail_sender.send_with_backoff(
            _SES_CONFIG, _message(), is_stopped=lambda: mail_sender.time.monotonic() >= 1
        )
    assert client.sent == 0


# ============================================================================
# Account state
# ============================================================================


def test_an_unlimited_quota_has_no_remainder():
    state = ses_sender.AccountState("HEALTHY", True, -1, 500, 14)
    assert state.remaining_24h is None


def test_the_remainder_never_goes_negative():
    state = ses_sender.AccountState("HEALTHY", True, 100, 150, 14)
    assert state.remaining_24h == 0


def test_account_state_reads_the_whole_quota(monkeypatch):
    client = _Client()
    client.get_account = lambda: {
        "EnforcementStatus": "probation",
        "SendingEnabled": True,
        "SendQuota": {
            "Max24HourSend": 50000,
            "SentLast24Hours": 1200,
            "MaxSendRate": 14,
        },
    }
    _install(monkeypatch, client)

    state = ses_sender.read_account_state(_SES_CONFIG)

    assert state.enforcement == ses_sender.ENFORCEMENT_REVIEW
    assert state.remaining_24h == 48800
    assert state.max_rate == 14
