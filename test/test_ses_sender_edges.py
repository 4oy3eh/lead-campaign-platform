"""Edges of shared.ses_sender that mutation testing found unchecked.

See docs/mutation_2026-12.md. No request leaves the machine: the SES client is
a stand-in, or a real boto3 client that is only inspected. Every address is
synthetic (``.example``).
"""

from __future__ import annotations

import smtplib
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText

import pytest
from botocore.exceptions import ClientError, NoCredentialsError

import shared.ses_sender as ses
from shared.ses_sender import AccountState
from shared.smtp_sender import SenderRejectedError, flatten_for_wire

SENDER = "info@sender.example"


def _config(**overrides) -> dict:
    config = {
        "from_email": SENDER,
        "aws_region": "eu-central-1",
        "aws_access_key_id": "AKIAEXAMPLE",
        "aws_secret_access_key": "secret",
    }
    config.update(overrides)
    return config


def _message(sender: str | None = f"Wir <{SENDER}>") -> MIMEMultipart:
    msg = MIMEMultipart("alternative")
    if sender is not None:
        msg["From"] = sender
    msg["To"] = "firm@customer.example"
    msg.attach(MIMEText("Guten Tag", "plain", "utf-8"))
    return msg


def _client_error(code: str, message: str = "", status: int = 400) -> ClientError:
    return ClientError(
        {"Error": {"Code": code, "Message": message or code},
         "ResponseMetadata": {"HTTPStatusCode": status}},
        "SendEmail",
    )


class _Client:
    """A stand-in SES client: an account, identities, and what it was sent."""

    def __init__(self, account=None, identities=None, raises=None, response=None):
        self.account = account if account is not None else {
            "SendingEnabled": True, "ProductionAccessEnabled": True,
            "EnforcementStatus": "HEALTHY",
            "SendQuota": {"Max24HourSend": 50000, "SentLast24Hours": 12, "MaxSendRate": 14},
        }
        self.identities = identities if identities is not None else {"sender.example": True}
        self.raises = raises or {}
        self.response = response if response is not None else {"MessageId": "ses-1"}
        self.request = None

    def _maybe_raise(self, stage):
        if stage in self.raises:
            raise self.raises[stage]

    def get_account(self):
        self._maybe_raise("account")
        return self.account

    def get_email_identity(self, EmailIdentity):  # noqa: N803 - boto3's own name
        self._maybe_raise("identity")
        if EmailIdentity not in self.identities:
            raise _client_error("NotFoundException", status=404)
        return {"VerifiedForSendingStatus": self.identities[EmailIdentity]}

    def send_email(self, **request):
        self.request = request
        return self.response


@pytest.fixture
def client(monkeypatch):
    """Install a stand-in client; ``client(...)`` builds and returns it."""
    built: list = []
    ses.clear_caches()

    def _install(**kwargs) -> _Client:
        stand_in = _Client(**kwargs)

        def build(config):
            built.append(config)
            return stand_in

        monkeypatch.setattr(ses, "_build_client", build)
        stand_in.built_with = built
        return stand_in

    yield _install
    ses.clear_caches()


@pytest.fixture
def no_wait(monkeypatch):
    """The rate gate's clock and sleep, under the test's control."""
    clock = {"now": 1000.0}
    waits: list = []
    monkeypatch.setattr(ses.time, "monotonic", lambda: clock["now"])
    monkeypatch.setattr(ses.time, "sleep", lambda seconds: waits.append(seconds))
    ses.clear_caches()
    yield clock, waits
    ses.clear_caches()


# ============================================================================
# The account state the guard judges
# ============================================================================


def test_the_account_state_is_read_field_by_field(client):
    client(account={
        "EnforcementStatus": "probation", "SendingEnabled": True,
        "SendQuota": {"Max24HourSend": 50000, "SentLast24Hours": 12, "MaxSendRate": 14},
    })
    assert ses.read_account_state(_config()) == AccountState("PROBATION", True, 50000.0, 12.0, 14.0)


def test_an_account_without_any_field_is_unlimited_and_not_sending(client):
    """No quota means unlimited (-1); no switch means sending is off."""
    client(account={})
    state = ses.read_account_state(_config())
    assert state == AccountState("", False, -1.0, 0.0, 0.0)
    assert state.remaining_24h is None


def test_a_failed_account_read_is_translated(client):
    client(raises={"account": _client_error("AccessDeniedException")})
    with pytest.raises(smtplib.SMTPAuthenticationError):
        ses.read_account_state(_config())


# ============================================================================
# The translation table: reply codes and the status fallbacks
# ============================================================================


@pytest.mark.parametrize("error, code", [
    (_client_error("AccessDeniedException"), 535),
    (_client_error("MessageRejected", "Content rejected"), 550),
    (_client_error("SomethingNew"), 550),
    (_client_error("SomethingNew", status=429), 451),
    (_client_error("SomethingNew", status=500), 451),
    (NoCredentialsError(), 535),
], ids=["auth", "rejected", "unknown 4xx", "429 throttles", "500 is the service", "no key"])
def test_each_translation_carries_its_reply_code(error, code):
    assert ses._translate(error, SENDER).smtp_code == code


def test_a_rejected_mail_names_the_sender():
    refused = ses._translate(_client_error("MessageRejected", "Content rejected"), SENDER)
    assert isinstance(refused, smtplib.SMTPSenderRefused)
    assert refused.sender == SENDER


def test_a_429_is_a_rate_limit():
    assert isinstance(ses._translate(_client_error("SomethingNew", status=429), SENDER),
                      ses.SendRateExceeded)


def test_a_rate_limit_is_a_451():
    assert ses.SendRateExceeded("slow down").smtp_code == 451


# ============================================================================
# ses_send
# ============================================================================


def test_the_envelope_sender_comes_from_the_message(client, no_wait):
    stand_in = client()
    ses.ses_send(_config(from_email="other@sender.example"), _message())
    assert stand_in.request["FromEmailAddress"] == SENDER


def test_without_a_from_header_the_profile_address_is_the_sender(client, no_wait):
    stand_in = client()
    ses.ses_send(_config(from_email=f"  {SENDER} "), _message(sender=None))
    assert stand_in.request["FromEmailAddress"] == SENDER


def test_a_response_without_an_id_returns_an_empty_id(client, no_wait):
    client(response={})
    assert ses.ses_send(_config(), _message()) == ""


def test_a_message_of_exactly_the_limit_is_sent(client, no_wait, monkeypatch):
    stand_in = client()
    msg = _message()
    monkeypatch.setattr(ses, "MAX_RAW_BYTES", len(flatten_for_wire(msg)))
    ses.ses_send(_config(), msg)
    assert stand_in.request is not None


def test_the_client_is_built_from_the_profile_credentials(client, no_wait):
    stand_in = client()
    ses.ses_send(_config(), _message())
    assert stand_in.built_with == [_config()]


@pytest.mark.parametrize("field", ["aws_region", "aws_secret_access_key"])
def test_other_credentials_get_their_own_client(client, field):
    stand_in = client()
    ses._client_for(_config())
    ses._client_for(_config(**{field: "changed"}))
    assert len(stand_in.built_with) == 2


def test_the_public_builder_passes_the_credentials_on():
    assert ses.build_client(_config(aws_region="eu-west-1")).meta.region_name == "eu-west-1"


def test_the_real_client_carries_region_keys_and_timeouts():
    built = ses._build_client(_config())
    credentials = built._request_signer._credentials
    assert built.meta.region_name == "eu-central-1"
    assert (credentials.access_key, credentials.secret_key) == ("AKIAEXAMPLE", "secret")
    assert (built.meta.config.connect_timeout, built.meta.config.read_timeout) == (10, 30)


# ============================================================================
# The rate gate
# ============================================================================


def _rate_client(rate):
    return type("Rate", (), {"get_account": lambda self: {"SendQuota": {"MaxSendRate": rate}}})()


def test_sends_are_spaced_to_nine_tenths_of_the_account_rate(no_wait):
    _clock, waits = no_wait
    rate_client = _rate_client(10)
    ses._wait_for_send_slot(rate_client, 1)
    ses._wait_for_send_slot(rate_client, 1)
    assert waits == [pytest.approx(1 / 9)]


def test_a_mail_with_a_copy_takes_two_slots(no_wait):
    _clock, waits = no_wait
    rate_client = _rate_client(10)
    ses._wait_for_send_slot(rate_client, 2)
    ses._wait_for_send_slot(rate_client, 1)
    assert waits == [pytest.approx(2 / 9)]


def test_a_rate_below_one_per_second_still_paces(no_wait):
    _clock, waits = no_wait
    rate_client = _rate_client(0.5)
    ses._wait_for_send_slot(rate_client, 1)
    ses._wait_for_send_slot(rate_client, 1)
    assert waits == [pytest.approx(1 / 0.45)]


def test_a_short_wait_is_still_waited(no_wait):
    clock, waits = no_wait
    rate_client = _rate_client(10)
    ses._wait_for_send_slot(rate_client, 1)
    clock["now"] += 0.05
    ses._wait_for_send_slot(rate_client, 1)
    assert waits == [pytest.approx(1 / 9 - 0.05)]


def test_an_unknown_rate_waits_for_nothing(no_wait):
    _clock, waits = no_wait
    rate_client = _rate_client(None)
    ses._wait_for_send_slot(rate_client, 1)
    ses._wait_for_send_slot(rate_client, 1)
    assert waits == []


def test_the_rate_is_read_again_after_the_retry_interval(no_wait):
    clock, _waits = no_wait
    gate = ses._SendRateGate()
    assert gate.refresh_due() is True
    clock["now"] += 1
    assert gate.refresh_due() is False
    clock["now"] += ses._RATE_RETRY_SECONDS - 1
    assert gate.refresh_due() is True


# ============================================================================
# Causes, proxies, identities
# ============================================================================


def test_a_cause_chain_that_loops_ends():
    first, second = RuntimeError("first"), RuntimeError("second")
    first.__context__, second.__context__ = second, first
    assert list(ses._causes(first)) == [first, second]


@pytest.mark.parametrize("exc", [
    OSError("Connection reset by peer"),
    RuntimeError("Tunnel connection failed: 407"),
], ids=["other socket error", "not a socket error"])
def test_only_the_proxy_s_own_refusal_means_nothing_was_sent(exc):
    assert ses._proxy_passed_nothing_on(exc) is False


def test_the_sender_identity_is_looked_up_in_lower_case(client):
    client(identities={SENDER: True})
    ses.verify_ses(_config(from_email="Info@Sender.example"))


def test_verify_builds_the_client_from_the_profile(client):
    stand_in = client()
    ses.verify_ses(_config())
    assert stand_in.built_with == [_config()]


@pytest.mark.parametrize("stage", ["account", "identity"])
def test_a_failed_lookup_in_the_preflight_is_translated(client, stage):
    client(raises={stage: _client_error("AccessDeniedException")})
    with pytest.raises(smtplib.SMTPAuthenticationError):
        ses.verify_ses(_config())


@pytest.mark.parametrize("stage", ["account", "identity"])
def test_a_rejection_in_the_preflight_names_the_sender(client, stage):
    client(raises={stage: _client_error("MessageRejected", "Rejected")})
    with pytest.raises(smtplib.SMTPSenderRefused) as refused:
        ses.verify_ses(_config())
    assert refused.value.sender == SENDER


def test_a_failed_sandbox_lookup_names_the_sender(client):
    stand_in = client(account={"SendingEnabled": True, "ProductionAccessEnabled": False})
    stand_in.get_email_identity = _failing_after_sender(stand_in)
    with pytest.raises(smtplib.SMTPSenderRefused) as refused:
        ses.verify_ses(_config(), probe_recipient="tester@verified.example")
    assert refused.value.sender == SENDER


def _failing_after_sender(stand_in):
    lookup = stand_in.get_email_identity

    def get_email_identity(EmailIdentity):  # noqa: N803 - boto3's own name
        if EmailIdentity.endswith("verified.example"):
            raise _client_error("MessageRejected", "Rejected")
        return lookup(EmailIdentity=EmailIdentity)

    return get_email_identity


def test_an_account_without_the_sending_switch_is_refused(client):
    client(account={"ProductionAccessEnabled": True})
    with pytest.raises(SenderRejectedError):
        ses.verify_ses(_config())


def test_an_account_without_production_access_is_the_sandbox(client):
    client(account={"SendingEnabled": True})
    with pytest.raises(SenderRejectedError, match="sandbox"):
        ses.verify_ses(_config())


def test_in_the_sandbox_a_verified_recipient_domain_is_enough(client):
    client(account={"SendingEnabled": True},
           identities={"sender.example": True, "verified.example": True})
    ses.verify_ses(_config(), probe_recipient="tester@Verified.example")
