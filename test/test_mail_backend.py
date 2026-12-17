#!/usr/bin/env python3
"""The two send backends must coexist without reaching into each other.

SMTP and Amazon SES are selected by one app-wide switch and share one config
dict, so the ways they can interfere are not hypothetical:

1. A near-miss on the backend name must resolve to SES, not silently route a
   whole campaign through the relay that refuses 86 of the 88 sender domains.
   Genuinely unknown values must still degrade to SMTP, because an app that
   cannot send at all is worse than one sending over the old transport.
2. Neither backend may read the other's credentials out of the shared dict.
3. Both must put the same bytes on the wire. There are two serialisers now —
   ``smtplib.send_message`` and ``flatten_for_wire`` — and a difference between
   them would show up as mail that renders in one backend and not the other.
4. SES selected but not configured must fail, not fall back. A silent fallback
   would send as an address the relay refuses and report a provider error.

Run:
    python -m pytest test/test_mail_backend.py -v
"""

import copy
import io
import os
import re
import smtplib
import sys
from email.generator import BytesGenerator
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from types import SimpleNamespace

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from shared import mail_sender  # noqa: E402
from shared import ses_sender  # noqa: E402
from shared import smtp_sender  # noqa: E402
from shared.campaign_settings import (  # noqa: E402
    BACKEND_SES,
    BACKEND_SMTP,
    MAIL_BACKEND,
    normalize_mail_backend,
)
from shared.smtp_sender import flatten_for_wire  # noqa: E402

SENDER = "mara.beispiel@muster-beratung.example"
MONITOR = "monitor@mxmuster.de"


def _both_credentials() -> dict:
    """One dict carrying BOTH backends' settings, as the builders emit it."""
    return {
        "smtp_host": "mail.norvia.de",
        "smtp_port": 587,
        "smtp_user": "mailing.mailbox@portal-service.example",
        "smtp_password": "relay-password",
        "from_email": SENDER,
        "from_name": "Mara Beispiel",
        "silent_bcc": [MONITOR],
        "backend": BACKEND_SES,
        "aws_region": "eu-central-1",
        "aws_access_key_id": "AKIAEXAMPLE",
        "aws_secret_access_key": "aws-secret",
        "aws_configuration_set": "",
    }


def _message() -> MIMEMultipart:
    msg = MIMEMultipart("alternative")
    msg["From"] = f"Mara Beispiel <{SENDER}>"
    msg["To"] = "firma@example.de"
    msg["Subject"] = "Zusammenarbeit"
    msg["BCC"] = MONITOR
    msg.attach(MIMEText("Mit freundlichen Grüßen", "plain", "utf-8"))
    msg.attach(MIMEText("<p>Mit freundlichen Grüßen</p>", "html", "utf-8"))
    return msg


class _Spy(dict):
    """A config dict that records which keys were looked at."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.read: set = set()

    def __getitem__(self, key):
        self.read.add(key)
        return super().__getitem__(key)

    def get(self, key, default=None):
        self.read.add(key)
        return super().get(key, default)


# ============================================================================
# 1. Which backend a stored value means
# ============================================================================

@pytest.mark.parametrize("spelling", [
    "ses_api", "ses", "SES", " ses_api ", "sesv2", "ses-api",
    "aws", "aws_ses", "amazon_ses", "Amazon SES", "AMAZONSES",
])
def test_every_plausible_spelling_of_amazon_ses_selects_ses(spelling):
    """A one-word typo must not reroute a campaign to the old relay.

    It would not announce itself either: the sends fail one firm at a time with
    ``553 … Sender address rejected: not owned by user``, which reads as a
    provider problem rather than a config problem. ``diagnose_smtp.py`` takes
    ``--backend ses`` on its command line, so that near-miss in particular is
    one somebody will copy into config.json.
    """
    assert normalize_mail_backend(spelling) == BACKEND_SES


@pytest.mark.parametrize("spelling", ["smtp", "SMTP", " smtp ", "", None, 0, []])
def test_smtp_and_the_empty_cases_select_smtp(spelling):
    assert normalize_mail_backend(spelling) == BACKEND_SMTP


@pytest.mark.parametrize("spelling", ["norvia", "ses_apix", "sendgrid", "postfix"])
def test_a_genuinely_unknown_backend_still_degrades_to_smtp(spelling):
    """An app that cannot send at all is worse than one on the old transport."""
    assert normalize_mail_backend(spelling) == BACKEND_SMTP


def test_the_setting_resolves_the_same_way_as_the_normaliser():
    """The ladder and the normaliser must not disagree about one value."""
    for spelling in ("ses", "ses_api", "smtp", "nonsense", None):
        assert MAIL_BACKEND.resolve(
            config={"delivery": {"backend": spelling}}
        ) == normalize_mail_backend(spelling)


def test_a_config_without_a_delivery_section_sends_over_smtp():
    """Which is what every install does before anyone opens Settings."""
    assert MAIL_BACKEND.resolve(config={}) == BACKEND_SMTP
    assert mail_sender.backend_of({}) == BACKEND_SMTP


# ============================================================================
# 2. Neither backend reads the other's credentials
# ============================================================================

def test_the_ses_path_never_reads_an_smtp_credential(monkeypatch):
    """They share one dict, so nothing stops it but discipline — and this."""
    monkeypatch.setattr(
        ses_sender, "_build_client",
        lambda config: SimpleNamespace(send_email=lambda **r: {"MessageId": "x"}),
    )
    config = _Spy(_both_credentials())
    mail_sender.send(config, _message())

    leaked = {k for k in config.read if k.startswith("smtp_")}
    assert not leaked, f"SES path read SMTP settings: {sorted(leaked)}"


def test_the_smtp_path_never_reads_an_aws_credential(monkeypatch):
    monkeypatch.setattr(smtp_sender, "smtp_send", lambda config, msg: None)
    config = _Spy({**_both_credentials(), "backend": BACKEND_SMTP})
    mail_sender.send(config, _message())

    leaked = {k for k in config.read if k.startswith("aws_")}
    assert not leaked, f"SMTP path read AWS settings: {sorted(leaked)}"


def test_only_the_ses_path_returns_a_provider_id(monkeypatch):
    """The SMTP return value is None on purpose: there our own Message-ID is
    what reached the recipient, so there is nothing to reconcile."""
    monkeypatch.setattr(smtp_sender, "smtp_send", lambda config, msg: None)
    assert mail_sender.send(
        {**_both_credentials(), "backend": BACKEND_SMTP}, _message()
    ) is None

    monkeypatch.setattr(
        ses_sender, "_build_client",
        lambda config: SimpleNamespace(send_email=lambda **r: {"MessageId": "ses-id"}),
    )
    assert mail_sender.send(_both_credentials(), _message()) == "ses-id"


# ============================================================================
# 3. One message, two serialisers, the same bytes
# ============================================================================

def _smtplib_wire_bytes(msg: MIMEMultipart) -> bytes:
    """Exactly what ``smtplib.SMTP.send_message`` transmits for *msg*."""
    out = copy.copy(msg)
    del out["Bcc"]
    del out["Resent-Bcc"]
    buffer = io.BytesIO()
    BytesGenerator(buffer, mangle_from_=False, policy=msg.policy).flatten(
        out, linesep="\r\n"
    )
    return buffer.getvalue()


def test_both_backends_put_the_same_bytes_on_the_wire():
    """Apart from the MIME boundary, which is generated fresh per flatten.

    A difference here is mail that renders under one backend and not the other,
    and nothing in the send path would report it.
    """
    msg = _message()

    def without_boundary(raw: bytes) -> bytes:
        return re.sub(rb"=+\d{10,}==", b"<BOUNDARY>", raw)

    assert without_boundary(flatten_for_wire(msg)) == without_boundary(
        _smtplib_wire_bytes(msg)
    )


def test_neither_serialiser_mutates_the_message():
    """A delivery attempt is retried with the same object."""
    msg = _message()
    flatten_for_wire(msg)
    _smtplib_wire_bytes(msg)

    assert msg["BCC"] == MONITOR
    assert msg["To"] == "firma@example.de"


# ============================================================================
# 4. SES selected but not usable must not fall back
# ============================================================================

@pytest.mark.parametrize(
    "missing", ["aws_region", "aws_access_key_id", "aws_secret_access_key"]
)
def test_incomplete_ses_settings_do_not_fall_back_to_smtp(missing, monkeypatch):
    """Falling back would send as an address the relay refuses and report the
    refusal as a provider error — the config mistake would never surface."""
    handed_to_smtp = []
    monkeypatch.setattr(
        smtp_sender, "smtp_send", lambda config, msg: handed_to_smtp.append(msg)
    )

    config = {**_both_credentials(), missing: ""}
    with pytest.raises(smtplib.SMTPNotSupportedError, match=missing):
        mail_sender.send(config, _message())

    assert not handed_to_smtp


def test_verify_dispatches_to_the_selected_backend(monkeypatch):
    """The preflight has to ask the backend that will actually send."""
    asked = []
    monkeypatch.setattr(
        smtp_sender, "verify_sender",
        lambda config, probe=None: asked.append(("smtp", probe)),
    )
    monkeypatch.setattr(
        ses_sender, "verify_ses",
        lambda config, probe=None: asked.append(("ses", probe)),
    )

    mail_sender.verify({**_both_credentials(), "backend": BACKEND_SMTP}, "a@b.de")
    mail_sender.verify(_both_credentials(), "a@b.de")

    assert asked == [("smtp", "a@b.de"), ("ses", "a@b.de")]
