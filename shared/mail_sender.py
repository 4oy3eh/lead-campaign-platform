#!/usr/bin/env python3
"""Which transport puts an outgoing mail on the wire — the one place that picks.

Two backends exist. :mod:`shared.smtp_sender` talks SMTP to a relay;
:mod:`shared.ses_sender` calls the Amazon SES v2 API. They take the same
``(config, msg)`` pair and raise the same ``smtplib`` exception types, so
every caller above this module is written once and knows about neither.

The choice is app-wide, read from ``config["delivery"]["backend"]`` and carried
into the send config by ``shared.campaign_run_config.build_smtp_config``.
There is deliberately no per-profile override: an AWS key authorises the
account rather than a mailbox, so all ~94 profiles share one set of
credentials and one switch moves them together.

**Why this is its own module** rather than a branch inside ``smtp_sender``:

- ``ses_sender`` imports the envelope and serialization helpers from
  ``smtp_sender``. Dispatching there would need the reverse import as well,
  resolvable only by hiding it inside a function.
- ``smtp_sender`` is also the MIME and body-markup module, imported by
  ``settings_tab``, ``followup_email_builder`` and ``company_tab``. None of
  them should pull an AWS SDK into their import graph.
- ``smtp_send`` dispatching to an HTTPS API, and ``verify_sender``'s docstring
  describing MAIL FROM and RCPT TO, would simply be untrue.

**Implementation constraint:** the two backends are called through their module
attribute (``smtp_sender.smtp_send(...)``), never through a name bound by
``from … import`` at module load. ``test/test_mailbox_probe.py`` monkeypatches
``shared.smtp_sender.verify_sender``; looking the attribute up at call time
keeps that interception working. A module-level binding would silently stop
intercepting and attempt a real connection from the test suite.
"""

from __future__ import annotations

import logging
import time
from email.mime.multipart import MIMEMultipart
from typing import Callable, Optional

from shared import ses_sender, smtp_sender
from shared.campaign_settings import (
    BACKEND_SES,
    BACKEND_SMTP,
    normalize_mail_backend,
)

logger = logging.getLogger(__name__)

__all__ = [
    "BACKEND_SES",
    "BACKEND_SMTP",
    "backend_of",
    "send",
    "send_with_backoff",
    "verify",
]

#: Waits before attempts 2..n after SES refuses a mail for its per-second rate.
#: Adds up to about three minutes; AWS advises waiting up to ten before giving
#: up, and past that the caller's own failure handling takes over.
_RATE_BACKOFF_SECONDS = (1, 2, 4, 8, 16, 32, 60, 60)


def backend_of(config: dict) -> str:
    """Return the backend named by *config*, degraded to something sendable.

    Args:
        config: The worker-facing send config. A missing or unrecognised
            ``backend`` key means SMTP — see
            :func:`shared.campaign_settings.normalize_mail_backend` for why a
            typo must not leave the app unable to send at all.

    Returns:
        ``"smtp"`` or ``"ses_api"``.
    """
    return normalize_mail_backend(config.get("backend"))


def send(config: dict, msg: MIMEMultipart) -> Optional[str]:
    """Deliver *msg* over whichever backend is configured.

    Args:
        config: Send config — the SMTP credentials, the AWS credentials, or
            both. Only the keys the chosen backend needs are read.
        msg: Fully assembled MIME message, From/To/Subject already set.

    Returns:
        The identifier the provider assigned, when it hands one back. SES
        returns a MessageId, which is the only key its bounce and complaint
        events carry — worth recording, because SES overwrites the
        ``Message-ID`` header the app generated. SMTP returns None: there the
        app's own Message-ID is what went on the wire, so there is nothing to
        reconcile.

    Raises:
        DeliveryUnknownError: The mail may have arrived. Never send it again.
        smtplib.SMTPException or subclass, OSError: as
            :func:`shared.smtp_sender.smtp_send` documents. The SES backend
            raises the same types; see :func:`shared.ses_sender._translate`.
    """
    backend = backend_of(config)
    if backend == BACKEND_SES:
        return ses_sender.ses_send(config, msg)
    smtp_sender.smtp_send(config, msg)
    return None


def send_with_backoff(
    config: dict,
    msg: MIMEMultipart,
    is_stopped: Optional[Callable[[], bool]] = None,
) -> Optional[str]:
    """Deliver *msg*, waiting out a per-second rate refusal.

    Only ``SendRateExceeded`` is retried. AWS drops such a message without
    trying to deliver it, so this cannot produce a second copy. The follow-up workers have no retry of their own, so without
    this one throttled mail meant one firm reported as failed.

    Args:
        config: Same dict :func:`send` takes.
        msg: Fully assembled MIME message.
        is_stopped: Checked during the waits, so Stop is not held up by them.

    Returns:
        What :func:`send` returned.

    Raises:
        shared.ses_sender.SendRateExceeded: Still refused after the last wait,
            or the run was stopped.
        DeliveryUnknownError, smtplib.SMTPException or subclass, OSError: as
            :func:`send`.
    """
    for wait in _RATE_BACKOFF_SECONDS:
        try:
            return send(config, msg)
        except ses_sender.SendRateExceeded as exc:
            logger.warning(f"SES rate exceeded, trying again in {wait}s: {exc}")
            deadline = time.monotonic() + wait
            while True:  # the last look for Stop comes after the last sleep
                if is_stopped is not None and is_stopped():
                    raise
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                time.sleep(min(0.2, remaining))
    return send(config, msg)


def verify(config: dict, probe_recipient: Optional[str] = None) -> None:
    """Check that this sender could send, without sending anything.

    Args:
        config: Same dict :func:`send` takes.
        probe_recipient: The address mail will actually go to when that is
            known and fixed — the test-mode recipient. SMTP names it in the
            throwaway ``RCPT TO``; SES needs it because while the account is
            in the sandbox the recipient must be a verified identity too.
            ``None`` means "arbitrary recipients".

    Raises:
        shared.smtp_sender.SenderRejectedError: this sender will not be
            accepted, with the reason in the message.
        smtplib.SMTPException or subclass, OSError: credentials, connection or
            configuration failures.
    """
    backend = backend_of(config)
    if backend == BACKEND_SES:
        ses_sender.verify_ses(config, probe_recipient)
        return
    smtp_sender.verify_sender(config, probe_recipient)
