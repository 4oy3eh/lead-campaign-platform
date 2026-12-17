#!/usr/bin/env python3
"""Amazon SES v2 as a sending transport — the alternative to plain SMTP.

Why this exists: the customer's relay authorises a sender by mailbox login and
accepts only ``@example.de`` (``553 5.7.1 … Sender address rejected: not owned by
user …``), while the profiles send from 86 different domains — so most of them
cannot deliver at all. SES authorises a *verified identity* instead of a
mailbox, which is what removes that wall.

This module is deliberately a drop-in for :mod:`shared.smtp_sender`:
:func:`ses_send` takes the same ``(config, msg)`` pair and raises the same
``smtplib`` exception types, so ``workers.email_worker.is_transient_send_error``
and the retry ladder in all three send workers keep working untranslated.
Everything AWS-shaped is converted at this boundary by :func:`_translate` and
never leaves it.

Two things SES does that SMTP does not, both documented by AWS:

- It **overrides** the ``Message-ID`` and ``Date`` headers with its own values.
  The reply-matching key is the Message-ID we persist, so the senders also echo
  our id in ``References`` (which SES leaves alone) and tag the mail with
  ``X-LCP-Mail-ID``. See :mod:`workers.reply_scanner`.
- It gives **no per-recipient verdict**. There is no ``RCPT TO`` stage, so the
  "every addressee refused, only the monitoring copy got through" guard in
  ``smtp_send`` has no analogue here: SES accepts the message and bounces
  asynchronously into the reply mailbox instead.

Inbound is not handled here and cannot be — SES has no IMAP and can only drop
received mail into S3, SNS or Lambda. The firms' answers keep arriving in the
mailbox :mod:`shared.reply_mailbox` resolves, which is why a profile's
``smtp.host`` / ``user`` / ``password`` must stay filled in even while this
backend is active.
"""

from __future__ import annotations

import logging
import smtplib
import ssl
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass
from email.mime.multipart import MIMEMultipart
from email.utils import parseaddr
from typing import Any, Optional

from shared.delivery_outcome import DeliveryUnknownError
from shared.smtp_sender import (
    NoRecipientsError,
    SenderRejectedError,
    envelope_by_header,
    envelope_recipients,
    flatten_for_wire,
)

logger = logging.getLogger(__name__)

#: Largest raw message SES v2 and its SMTP interface accept, after base64
#: (AWS "Service quotas in Amazon SES"). The v1 API stopped at 10 MB; we are
#: on v2. Checked locally so an oversized attachment names itself instead of
#: coming back as a generic BadRequestException.
MAX_RAW_BYTES = 40 * 1024 * 1024

#: Error codes that mean "these credentials cannot send", whatever the message
#: says. Two come from SES itself, the rest from AWS request signing and IAM.
#: All are translated to ``SMTPAuthenticationError``, which is the one
#: exception ``EmailWorker._send_with_retries`` turns into a campaign pause —
#: the right response, because every remaining firm would fail identically.
_AUTH_ERROR_CODES = frozenset({
    "AccountSuspendedException",
    "SendingPausedException",
    "AccessDenied",
    "AccessDeniedException",
    "AuthFailure",
    "ExpiredToken",
    "ExpiredTokenException",
    "InvalidAccessKeyId",
    "InvalidClientTokenId",
    "InvalidSignatureException",
    "SignatureDoesNotMatch",
    "UnrecognizedClientException",
})

#: Codes that say "the sender identity is the problem", not the message and not
#: the credentials. ``SenderRejectedError`` is already special-cased by
#: ``workers.mailbox_probe_worker.probe_smtp`` into its own UI wording.
_SENDER_ERROR_CODES = frozenset({
    "MailFromDomainNotVerifiedException",
    "NotFoundException",
})

#: Codes worth another attempt: SES's own internal faults.
_TRANSIENT_ERROR_CODES = frozenset({
    "InternalServiceErrorException",
})

#: Codes that mean "slower". ``ThrottlingException`` is what the AWS guide names
#: for both quota errors, ``TooManyRequestsException`` what the v2 API reference
#: lists; neither page ties a code to a limit, which is why :func:`_translate`
#: reads the message first.
_THROTTLE_ERROR_CODES = frozenset({
    "TooManyRequestsException",
    "ThrottlingException",
    "Throttling",
})

#: The two texts AWS documents for its two limits, in lower case.
_DAILY_QUOTA_TEXT = "daily message quota exceeded"
_SEND_RATE_TEXT = "maximum sending rate exceeded"

#: ``GetAccount.EnforcementStatus`` values (API reference). PROBATION is the
#: review: AWS still accepts mail, and advises stopping until the cause is fixed.
ENFORCEMENT_HEALTHY = "HEALTHY"
ENFORCEMENT_REVIEW = "PROBATION"
ENFORCEMENT_PAUSED = "SHUTDOWN"

#: Share of ``MaxSendRate`` actually used. The account is shared by every
#: profile and possibly by a second PC, which this process cannot see.
_RATE_SAFETY_FACTOR = 0.9

#: How long a known ``MaxSendRate`` is trusted, and how soon a failed read is
#: tried again. AWS raises the rate without telling anyone.
_RATE_REFRESH_SECONDS = 3600.0
_RATE_RETRY_SECONDS = 60.0


class SendingQuotaExhausted(smtplib.SMTPException):
    """The account's 24-hour SES sending quota is used up.

    Deliberately not an ``SMTPResponseException`` with a 4xx code, which is how
    a "try again shortly" condition is spelled in this codebase: the quota
    window is up to 24 hours wide, so retrying it twice at 30 s and 60 s per
    firm would burn the rest of the campaign on attempts that cannot succeed.
    ``EmailWorker`` pauses the campaign on this instead.

    Also deliberately not ``SMTPAuthenticationError``, although that is the
    exception that already triggers the pause: the user would be told their
    login was rejected, which is both wrong and unactionable.
    """


class SendRateExceeded(smtplib.SMTPResponseException):
    """SES refused this mail for exceeding the per-second rate.

    AWS drops such a message rather than queueing it, so sending it again
    cannot produce a second copy. Unlike the quota this clears within seconds,
    so it stays a 4xx: ``is_transient_send_error`` reads it as worth retrying.
    See :func:`shared.mail_sender.send_with_backoff`.
    """

    def __init__(self, detail: str) -> None:
        """Wrap the SES error text.

        Args:
            detail: The error as SES reported it.
        """
        super().__init__(451, detail.encode())


@dataclass(frozen=True)
class AccountState:
    """What ``GetAccount`` says about the whole SES account.

    One AWS key serves every profile, so all of this is account-wide.

    Attributes:
        enforcement: ``EnforcementStatus``, upper-cased; empty when absent.
        sending_enabled: The switch set in the SES console. AWS's own review
            and pause do NOT change it; read :attr:`enforcement` for those.
        max_24h: ``Max24HourSend``; ``-1`` means unlimited.
        sent_24h: ``SentLast24Hours``, from every PC using this account.
        max_rate: ``MaxSendRate``, recipients per second.
    """

    enforcement: str
    sending_enabled: bool
    max_24h: float
    sent_24h: float
    max_rate: float

    @property
    def remaining_24h(self) -> Optional[float]:
        """Recipients left in the 24-hour quota, or None when it is unlimited."""
        if self.max_24h < 0:
            return None
        return max(0.0, self.max_24h - self.sent_24h)


class _SendRateGate:
    """Paces every send of this process to the account's rate.

    The rate belongs to the account while a delay belongs to one campaign, so
    ten campaigns at one mail a second are ten mails a second. Each caller
    reserves the next free moment under a lock and sleeps outside it, which
    keeps the spacing right however many threads are sending.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._rate: Optional[float] = None
        self._next_free = 0.0
        self._next_refresh = 0.0

    def refresh_due(self) -> bool:
        """Claim the next rate read; True for exactly one caller at a time."""
        now = time.monotonic()
        with self._lock:
            if now < self._next_refresh:
                return False
            self._next_refresh = now + _RATE_RETRY_SECONDS
            return True

    def set_rate(self, max_send_rate: float) -> None:
        """Adopt the account's rate.

        Args:
            max_send_rate: ``MaxSendRate``, recipients per second.
        """
        with self._lock:
            self._rate = (
                max_send_rate * _RATE_SAFETY_FACTOR if max_send_rate > 0 else None
            )
            self._next_refresh = time.monotonic() + _RATE_REFRESH_SECONDS

    def reserve(self, recipients: int) -> float:
        """Book the slot for one message.

        Args:
            recipients: Addresses in the envelope. SES counts recipients, so
                one mail with a Silent BCC copy takes two.

        Returns:
            Seconds to wait before sending; 0 while the rate is unknown, in
            which case ``send_with_backoff`` is what keeps the run going.
        """
        now = time.monotonic()
        with self._lock:
            if self._rate is None:
                return 0.0
            start = max(now, self._next_free)
            self._next_free = start + recipients / self._rate
            return start - now


_rate_gate = _SendRateGate()
_client_cache: dict = {}
_client_lock = threading.Lock()


def clear_caches() -> None:
    """Forget the cached clients and the learned rate."""
    global _rate_gate
    with _client_lock:
        _client_cache.clear()
    _rate_gate = _SendRateGate()


def _client_for(config: dict) -> Any:
    """Return the shared client for these credentials, building it once.

    A new client means a new TLS handshake to the region, measured at 0.44 s
    from Germany to us-west-2: more than the rest of a plain mail put together.
    boto3 clients are thread-safe, so every worker can share one.

    Args:
        config: Same dict :func:`_build_client` takes.

    Returns:
        A configured ``boto3`` SESv2 client.
    """
    key = tuple(
        str(config.get(name) or "").strip()
        for name in ("aws_region", "aws_access_key_id", "aws_secret_access_key")
    )
    with _client_lock:
        client = _client_cache.get(key)
        if client is None:
            client = _build_client(config)
            _client_cache[key] = client
        return client


def _wait_for_send_slot(client: Any, recipients: int) -> None:
    """Hold this send until the account's rate allows it.

    A rate that cannot be read is logged and not fatal: it must not cost a
    campaign, and a refusal from SES is handled by the backoff above this.

    Args:
        client: An SESv2 client.
        recipients: Addresses in the envelope.
    """
    gate = _rate_gate
    if gate.refresh_due():
        try:
            rate = (client.get_account().get("SendQuota") or {}).get("MaxSendRate")
            gate.set_rate(float(rate or 0))
        except Exception as exc:
            logger.warning(f"Could not read the SES sending rate: {exc}")
    wait = gate.reserve(recipients)
    if wait > 0:
        time.sleep(wait)


def build_client(config: dict) -> Any:
    """Public entry point for :func:`_build_client`.

    A wrapper rather than an alias, deliberately. ``test/test_ses_sender.py``
    and ``test/test_mail_backend.py`` monkeypatch ``_build_client`` by name in
    five places; calling it through the module global here keeps those patches
    effective, where ``build_client = _build_client`` would have bound the
    original function once at import and quietly bypassed them.

    Args:
        config: Same dict :func:`_build_client` takes.

    Returns:
        A configured ``boto3`` SESv2 client.

    Raises:
        smtplib.SMTPNotSupportedError: see :func:`_build_client`.
    """
    return _build_client(config)


def _build_client(config: dict) -> Any:
    """Build an SES v2 client from the app-level AWS credentials.

    ``boto3`` is imported here rather than at module level so that a machine
    which has not yet run ``update.bat`` still starts and still sends over
    SMTP. Sending goes through :func:`_client_for`, which keeps the result.

    Args:
        config: The worker-facing send config. Needs ``aws_region``,
            ``aws_access_key_id`` and ``aws_secret_access_key``; see
            ``shared.campaign_settings.delivery_credentials``, which reads all
            of them as one unit.

    Returns:
        A configured ``boto3`` SESv2 client.

    Raises:
        smtplib.SMTPNotSupportedError: boto3 is not installed, or the
            credentials are incomplete. Permanent either way, so the campaign
            preflight reports it instead of every firm failing in turn.
    """
    missing = [
        key
        for key in ("aws_region", "aws_access_key_id", "aws_secret_access_key")
        if not str(config.get(key) or "").strip()
    ]
    if missing:
        raise smtplib.SMTPNotSupportedError(
            f"Amazon SES is selected but not configured — missing "
            f"{', '.join(missing)}. Fill them in under Settings ▸ Delivery."
        )

    try:
        import boto3
        from botocore.config import Config as BotoConfig
    except ImportError as exc:
        raise smtplib.SMTPNotSupportedError(
            f"Amazon SES is selected but boto3 is not installed ({exc}). "
            f"Run: python -m pip install -r requirements.txt"
        ) from exc

    return boto3.client(
        "sesv2",
        region_name=str(config["aws_region"]).strip(),
        aws_access_key_id=str(config["aws_access_key_id"]).strip(),
        aws_secret_access_key=str(config["aws_secret_access_key"]).strip(),
        # max_attempts=0 disables botocore's own retries, which is essential
        # rather than tidy: its default mode re-POSTs SendEmail after a read
        # timeout, and SendEmail is not idempotent — the firm would receive a
        # second copy of a letter the app has recorded as sent once. Retrying
        # is EmailWorker._send_with_retries' job, and it retries the whole
        # transaction rather than an unknown-outcome request.
        config=BotoConfig(
            retries={"max_attempts": 0},
            connect_timeout=10,
            read_timeout=30,
        ),
    )


def _translate(exc: BaseException, sender: str) -> BaseException:
    """Map an AWS SDK failure onto the ``smtplib`` exception type that fits.

    The whole point of this function is that nothing above it has to know SES
    exists: ``is_transient_send_error`` keeps classifying by smtplib type, and
    the campaign-pause path keeps triggering on the same exception it always
    did. An unrecognised error is returned unchanged, which lands it in that
    classifier's "unknown means transient" default — the same treatment an
    unknown SMTP fault gets today.

    Args:
        exc: Whatever boto3 or botocore raised.
        sender: Envelope sender, needed to build ``SMTPSenderRefused``.

    Returns:
        The exception to raise. May be *exc* itself.
    """
    from botocore.exceptions import (
        ClientError,
        ConnectionClosedError,
        ConnectTimeoutError,
        EndpointConnectionError,
        HTTPClientError,
        NoCredentialsError,
        NoRegionError,
        ParamValidationError,
        PartialCredentialsError,
        ReadTimeoutError,
    )

    untrusted = _untrusted_certificate(exc)
    if untrusted is not None:
        return untrusted
    if isinstance(exc, ClientError):
        error = exc.response.get("Error", {}) or {}
        code = str(error.get("Code") or "")
        message = str(error.get("Message") or "") or str(exc)
        status = int(
            (exc.response.get("ResponseMetadata", {}) or {}).get("HTTPStatusCode")
            or 0
        )
        detail = f"SES {code}: {message}"

        # The text first: it is what AWS documents, and it tells the two limits
        # apart where the code does not. One clears in seconds, the other in
        # up to a day, and confusing them either pauses a campaign for nothing
        # or spends the rest of it on attempts that cannot succeed.
        lowered = message.lower()
        if _DAILY_QUOTA_TEXT in lowered:
            return SendingQuotaExhausted(detail)
        if _SEND_RATE_TEXT in lowered:
            return SendRateExceeded(detail)
        if code in _AUTH_ERROR_CODES:
            return smtplib.SMTPAuthenticationError(535, detail.encode())
        if code == "LimitExceededException":
            return SendingQuotaExhausted(detail)
        if code in _THROTTLE_ERROR_CODES or status == 429:
            return SendRateExceeded(detail)
        if code in _SENDER_ERROR_CODES:
            return SenderRejectedError(detail)
        if code == "MessageRejected":
            # The commonest SES rejection by far is an unverified From identity,
            # and it arrives as a plain MessageRejected. Routing it to
            # SenderRejectedError gets it the "the server will not accept this
            # sender" wording the Settings dialog already has.
            if "not verified" in message.lower():
                return SenderRejectedError(detail)
            return smtplib.SMTPSenderRefused(550, detail.encode(), sender)
        if code == "BadRequestException":
            return smtplib.SMTPNotSupportedError(detail)
        if code in _TRANSIENT_ERROR_CODES or status >= 500:
            return smtplib.SMTPResponseException(451, detail.encode())
        # An unrecognised 4xx from the service: the same request will be
        # refused again, so do not spend two retries on it.
        return smtplib.SMTPResponseException(550, detail.encode())

    if isinstance(exc, (NoCredentialsError, PartialCredentialsError)):
        return smtplib.SMTPAuthenticationError(535, str(exc).encode())
    if isinstance(exc, (NoRegionError, ParamValidationError)):
        return smtplib.SMTPNotSupportedError(str(exc))
    if isinstance(
        exc,
        (
            EndpointConnectionError,
            ConnectTimeoutError,
            ReadTimeoutError,
            ConnectionClosedError,
            HTTPClientError,
        ),
    ):
        return smtplib.SMTPServerDisconnected(str(exc))

    return exc


def _untrusted_certificate(exc: BaseException) -> Optional[ssl.SSLCertVerificationError]:
    """The certificate error behind *exc*, if the TLS handshake failed on it.

    The server's certificate is checked before a byte of the request is sent,
    so nothing reached SES. boto3 wraps the error in ``SSLError``, and behind a
    proxy in ``ProxyConnectionError``; the cause is found in the chain.

    Args:
        exc: Whatever boto3 or botocore raised.

    Returns:
        A fresh copy of the certificate error, or None. A copy, because the
        caller raises it ``from exc``, whose chain holds the original.
    """
    for cause in _causes(exc):
        if isinstance(cause, ssl.SSLCertVerificationError):
            return ssl.SSLCertVerificationError(*cause.args)
    return None


def _causes(exc: BaseException) -> Iterator[BaseException]:
    """*exc* and what caused it, each once."""
    seen: set[int] = set()
    cause: Optional[BaseException] = exc
    while cause is not None and id(cause) not in seen:
        yield cause
        seen.add(id(cause))
        cause = cause.__cause__ or cause.__context__


def _proxy_passed_nothing_on(exc: BaseException) -> bool:
    """Did the proxy refuse, or could it not be reached, before the request left?

    urllib3 says "could not connect to the proxy" both then and when a request
    the proxy passed on broke off afterwards (``RemoteDisconnected``). Only
    the cause tells them apart: a connection that was never opened or not
    in time, or a CONNECT the proxy answered with an error (407, 403, ...).

    Args:
        exc: Whatever boto3 raised.

    Returns:
        True when nothing can have reached SES.
    """
    from urllib3.exceptions import ConnectTimeoutError, NewConnectionError

    return any(
        isinstance(cause, (NewConnectionError, ConnectTimeoutError))
        or (type(cause) is OSError and str(cause).startswith("Tunnel connection failed"))
        for cause in _causes(exc)
    )


def _send_failure(exc: BaseException, sender: str) -> BaseException:
    """Tell a mail SES did not take from one it may have taken.

    Args:
        exc: Whatever ``send_email`` raised.
        sender: Envelope sender, for :func:`_translate`.

    Returns:
        The translated error when SES refused the mail or was never reached,
        otherwise a :class:`DeliveryUnknownError`.
    """
    from botocore.exceptions import (
        ClientError,
        ConnectTimeoutError,
        EndpointConnectionError,
        NoCredentialsError,
        NoRegionError,
        ParamValidationError,
        PartialCredentialsError,
    )

    translated = _translate(exc, sender)
    if isinstance(translated, ssl.SSLCertVerificationError):
        return translated
    if isinstance(exc, ClientError):
        # An internal error of the service (5xx), not a refusal. The rate
        # limit is a subclass.
        certain = not (type(translated) is smtplib.SMTPResponseException
                       and translated.smtp_code == 451)
    else:
        # Not every ProxyConnectionError: urllib3 also reports a request the
        # proxy passed on as "could not connect to the proxy" when the
        # connection then drops, because closing it resets what it knew about
        # the proxy. The cause tells them apart.
        certain = isinstance(exc, (
            ConnectTimeoutError, EndpointConnectionError,
            NoCredentialsError, PartialCredentialsError, NoRegionError, ParamValidationError,
        )) or _proxy_passed_nothing_on(exc)
    return translated if certain else DeliveryUnknownError(repr(exc))


def ses_send(config: dict, msg: MIMEMultipart) -> str:
    """Hand *msg* to Amazon SES for delivery.

    Mirrors :func:`shared.smtp_sender.smtp_send` so the two are
    interchangeable, with one addition: this returns the identifier SES
    assigned, because SES overwrites our ``Message-ID`` header and that
    identifier is the only key its bounce and complaint events carry.

    The envelope is passed as ``Destination`` rather than left to the headers,
    and the message bytes come from
    :func:`shared.smtp_sender.flatten_for_wire` — which removes ``Bcc`` and
    writes CRLF line endings. Handing ``msg.as_bytes()`` to SES instead would
    print the customer's Silent BCC address in every firm's copy.

    Args:
        config: Worker-facing send config: ``from_email`` and the ``aws_*``
            credentials. ``from_name`` is not read here; the display name is
            already in the message's own ``From`` header.
        msg: Fully assembled MIME message.

    Returns:
        The SES MessageId, or ``''`` if the response carried none.

    Raises:
        NoRecipientsError: no parsable recipient in To/Cc/Bcc.
        SendingQuotaExhausted: the 24-hour quota is used up.
        SendRateExceeded: SES refused the mail for its per-second rate.
        SenderRejectedError: the sender identity is not verified.
        ssl.SSLCertVerificationError: the server's certificate is not trusted;
            nothing was sent.
        DeliveryUnknownError: SES may have taken the mail.
        smtplib.SMTPException or subclass: everything else, mapped by
            :func:`_translate` to the type that classifies correctly upstream.
    """
    recipients = envelope_recipients(msg)
    if not recipients:
        listed = ", ".join(
            f"{header}={msg[header]!r}"
            for header in ("To", "Cc", "Bcc")
            if msg[header] is not None
        )
        raise NoRecipientsError(
            f"No usable recipient address in the message "
            f"({listed or 'To/Cc/Bcc all absent'})"
        )

    by_header = envelope_by_header(msg)
    destination = {
        "ToAddresses": by_header["To"],
        "CcAddresses": by_header["Cc"],
        "BccAddresses": by_header["Bcc"],
    }

    raw = flatten_for_wire(msg)
    if len(raw) > MAX_RAW_BYTES:
        raise smtplib.SMTPNotSupportedError(
            f"The message is {len(raw) / 1024 / 1024:.1f} MB, over the "
            f"{MAX_RAW_BYTES / 1024 / 1024:.0f} MB Amazon SES accepts. "
            f"Remove or shrink an attachment."
        )

    # The display name stays in the From header inside the raw content; the
    # envelope takes the bare address. Sending formataddr() here would put a
    # non-ASCII display name through a second, differently-encoded path.
    sender = parseaddr(msg.get("From", ""))[1] or str(
        config.get("from_email") or ""
    ).strip()

    request = {
        "FromEmailAddress": sender,
        "Destination": destination,
        "Content": {"Raw": {"Data": raw}},
    }
    configuration_set = str(config.get("aws_configuration_set") or "").strip()
    if configuration_set:
        request["ConfigurationSetName"] = configuration_set

    # The one line that says who actually went into the envelope. Without it a
    # recipient SES silently dropped can only be guessed at.
    logger.info(f"SES envelope → {', '.join(recipients)} (from {sender})")

    client = _client_for(config)
    _wait_for_send_slot(client, len(recipients))
    try:
        response = client.send_email(**request)
    except Exception as exc:
        raise _send_failure(exc, sender) from exc

    message_id = str(response.get("MessageId") or "")
    logger.info(f"✅ SES accepted the message as {message_id or '(no id returned)'}")
    return message_id


def _identity_status(client: Any, identity: str) -> Optional[bool]:
    """Ask SES about one identity.

    Args:
        client: An SESv2 client.
        identity: A domain or a full e-mail address.

    Returns:
        True when verified for sending, False when SES knows it but has not
        verified it yet, None when it is not an identity on this account at
        all.

    Raises:
        Whatever the SDK raises for anything other than "not found" —
        credentials and connectivity problems must not be reported as an
        unverified domain.
    """
    from botocore.exceptions import ClientError

    try:
        info = client.get_email_identity(EmailIdentity=identity)
    except ClientError as exc:
        code = str((exc.response.get("Error", {}) or {}).get("Code") or "")
        if code == "NotFoundException":
            return None
        raise
    return bool(info.get("VerifiedForSendingStatus"))


def _require_verified_sender(client: Any, sender: str) -> None:
    """Raise unless *sender* may be used as a From address.

    A domain identity covers every address on it, so the exact address is
    tried first and the domain second. That order matters for this customer:
    86 domains are verified as domains, and the addresses on them
    (``mara.beispiel@``, ``anton.musterberg@``) are never identities in their own
    right.

    Args:
        client: An SESv2 client.
        sender: The envelope sender.

    Raises:
        SenderRejectedError: neither the address nor its domain is a verified
            identity, or verification is still pending.
    """
    domain = sender.rsplit("@", 1)[-1].lower()

    # Both rungs are tried before giving up. Stopping at the first unverified
    # one would refuse a sender SES itself accepts: an address added as its own
    # identity and still waiting for its DKIM records does not stop the
    # VERIFIED DOMAIN underneath it from covering that same address. This
    # account carries five EMAIL_ADDRESS identities alongside nine domains, so
    # the shape is reachable rather than theoretical.
    pending: list = []
    for identity in (sender.lower(), domain):
        status = _identity_status(client, identity)
        if status is True:
            logger.info(f"✅ SES accepts {sender} as sender (identity {identity})")
            return
        if status is False:
            pending.append(identity)

    if pending:
        raise SenderRejectedError(
            f"The SES {'identities' if len(pending) > 1 else 'identity'} "
            f"{', '.join(pending)} exist but are not verified yet — the DKIM "
            f"records have not been published or not propagated. {sender} "
            f"cannot send until that is done."
        )
    raise SenderRejectedError(
        f"Neither {sender} nor its domain {domain} is a verified SES identity "
        f"in this region. Add the domain in SES and publish its three DKIM "
        f"CNAME records before sending from it."
    )


def verify_ses(config: dict, probe_recipient: Optional[str] = None) -> None:
    """Ask SES whether this profile can send at all, sending nothing.

    The counterpart of :func:`shared.smtp_sender.verify_sender`, and a better
    one: instead of inferring an answer from a throwaway ``RCPT TO``, it asks
    the three questions that actually decide the outcome — is the account
    allowed to send, is this profile's sender verified, and does the sandbox
    still restrict who may receive.

    This matters more here than on SMTP. The backend switch is app-wide, so
    turning SES on moves all ~94 profiles at once while only a fraction of the
    86 sender domains may be verified. Without this check each unverified
    profile would discover the problem one firm at a time, every time after a
    full AI generation and PDF build.

    Args:
        config: Same dict :func:`ses_send` takes.
        probe_recipient: The address mail will actually go to, when that is
            known and fixed — i.e. the test-mode recipient. While the account
            is in the SES sandbox the *recipient* must be a verified identity
            too, so this is what makes a test-mode campaign verifiable in
            advance. ``None`` means "arbitrary recipients", which the sandbox
            cannot serve.

    Raises:
        SenderRejectedError: the account cannot send, the sender is not
            verified, or the sandbox forbids the intended recipient.
        smtplib.SMTPException or subclass: credentials or connectivity, mapped
            by :func:`_translate`.
    """
    sender = str(config.get("from_email") or "").strip()
    if "@" not in sender:
        raise SenderRejectedError(
            f"This profile has no usable From address ({sender!r}), so there is "
            f"no SES identity to send as."
        )

    client = _build_client(config)
    try:
        account = client.get_account()
    except Exception as exc:
        raise _translate(exc, sender) from exc

    if not account.get("SendingEnabled", False):
        raise SenderRejectedError(
            "Amazon SES has sending disabled for this account in this region. "
            "Check the SES console."
        )

    # Only a pause stops a campaign here. Under review AWS still accepts mail,
    # and a review can last days: refusing would stop every profile for all of
    # it. controllers.ses_account_guard asks the operator instead.
    enforcement = str(account.get("EnforcementStatus") or "").upper()
    if enforcement == ENFORCEMENT_PAUSED:
        raise SenderRejectedError(
            f"Amazon SES has paused sending for this account ({enforcement}). "
            f"Nothing can be sent until AWS lifts it: answer the case in the "
            f"AWS Support Center."
        )
    if enforcement and enforcement != ENFORCEMENT_HEALTHY:
        logger.warning(
            f"⚠️ SES account status is {enforcement}, not HEALTHY — mail is still "
            f"accepted, but the cause needs fixing."
        )

    try:
        _require_verified_sender(client, sender)
    except Exception as exc:
        raise _translate(exc, sender) from exc

    # A configuration set that does not exist fails EVERY send with
    # NotFoundException, and nothing above would have asked about it: the
    # identity check passes, the campaign starts, and then all ~500 firms fail
    # one at a time. One call settles it, and only when the field is filled in.
    configuration_set = str(config.get("aws_configuration_set") or "").strip()
    if configuration_set:
        try:
            client.get_configuration_set(ConfigurationSetName=configuration_set)
        except Exception as exc:
            raise SenderRejectedError(
                f"The Amazon SES configuration set {configuration_set!r} does "
                f"not exist in this region — clear the field under "
                f"Settings ▸ Delivery or create it in SES. ({exc})"
            ) from exc

    if not account.get("ProductionAccessEnabled", False):
        # The sandbox is a hard stop for a real campaign and merely a
        # constraint for a test run, so it is judged against what the caller
        # says the recipients will be.
        if not probe_recipient or "@" not in probe_recipient:
            raise SenderRejectedError(
                "This SES account is still in the sandbox: it can only send to "
                "verified addresses, at most 200 mails per 24 hours. Request "
                "production access before running a campaign."
            )
        try:
            allowed = any(
                _identity_status(client, identity) is True
                for identity in (
                    probe_recipient.strip().lower(),
                    probe_recipient.strip().rsplit("@", 1)[-1].lower(),
                )
            )
        except Exception as exc:
            raise _translate(exc, sender) from exc
        if not allowed:
            raise SenderRejectedError(
                f"This SES account is in the sandbox, and {probe_recipient} is "
                f"not a verified identity — the mail would be refused. Verify "
                f"that address in SES, or request production access."
            )
        logger.warning(
            f"⚠️ SES account is in the sandbox — only verified recipients can "
            f"be reached. {probe_recipient} is verified, so this test run works."
        )

    quota = account.get("SendQuota", {}) or {}
    logger.info(
        f"SES account OK — sent {quota.get('SentLast24Hours', '?')} of "
        f"{quota.get('Max24HourSend', '?')} in the last 24 h, "
        f"max {quota.get('MaxSendRate', '?')}/s"
    )


def read_account_state(config: dict) -> AccountState:
    """Read the account-wide status and quota in one ``GetAccount`` call.

    Args:
        config: Same dict :func:`ses_send` takes.

    Returns:
        The account's current state.

    Raises:
        smtplib.SMTPException or subclass: credentials or connectivity, mapped
            by :func:`_translate`.
    """
    client = _client_for(config)
    try:
        account = client.get_account()
    except Exception as exc:
        raise _translate(exc, "") from exc
    quota = account.get("SendQuota") or {}
    return AccountState(
        enforcement=str(account.get("EnforcementStatus") or "").upper(),
        sending_enabled=bool(account.get("SendingEnabled", False)),
        max_24h=float(quota.get("Max24HourSend", -1)),
        sent_24h=float(quota.get("SentLast24Hours", 0)),
        max_rate=float(quota.get("MaxSendRate", 0)),
    )
