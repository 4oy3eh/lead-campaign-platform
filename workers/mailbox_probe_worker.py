#!/usr/bin/env python3
"""The "Test SMTP" / "Test IMAP" probes, off the GUI thread.

Both used to run inline from the Company tab: `verify_sender` opens an SMTP
connection with a 30 s timeout, and `probe_mailbox` logs in over IMAP and then
selects every folder in turn. On a slow server the window was frozen for the
whole of it, with no way to cancel.

**A probe must not raise.** `workers.async_runner.AsyncRunner` logs an exception
and emits nothing, so a raising probe would leave the user with a button that
did nothing at all - strictly worse than the freeze it replaced. Everything is
caught here and comes back as a :class:`ProbeResult`.
"""

from __future__ import annotations

import logging
import ssl
from dataclasses import dataclass, field
from typing import Any, Dict, Optional

from shared.i18n import tr
from shared.i18n_keys import K

logger = logging.getLogger(__name__)

__all__ = ["ProbeResult", "probe_imap", "probe_smtp"]

#: The two kinds of probe, so one result type can serve both.
KIND_SMTP = "smtp"
KIND_IMAP = "imap"


@dataclass(frozen=True)
class ProbeResult:
    """What a probe found. Never an exception.

    Attributes:
        kind: ``"smtp"`` or ``"imap"``.
        ok: The server answered and accepted us.
        error: Why not, when ``ok`` is False.
        sender_rejected: SMTP only. The connection and the login worked but the
            From address is not one this account may send as. A distinct case
            because it is the customer's actual situation and needs its own
            wording - the relay answers MAIL FROM with 250 and only refuses at
            RCPT TO, so anything that stops earlier reports a false pass.
        info: IMAP only. ``{"folders": [...], "inbox_count": int, "total": int}``.
    """

    kind: str
    ok: bool
    error: str = ""
    sender_rejected: bool = False
    info: Dict[str, Any] = field(default_factory=dict)


def _reason(exc: BaseException) -> str:
    """What the user reads for a failed probe; an untrusted certificate says so.

    Args:
        exc: The failure, possibly wrapping the certificate error.
    """
    cause: BaseException | None = exc
    while cause is not None:
        if isinstance(cause, ssl.SSLCertVerificationError):
            return tr(K.settings.untrusted_certificate, detail=cause)
        cause = cause.__cause__ or cause.__context__
    return str(exc)


def probe_smtp(smtp_config: dict, probe_recipient: Optional[str] = None) -> ProbeResult:
    """Connect, authenticate and check the From address is accepted.

    Args:
        smtp_config: Worker-shape send config, snapshotted by the caller before
            the probe is queued - the user may keep typing while it runs. Its
            ``backend`` key decides whether SMTP or Amazon SES is probed.
        probe_recipient: The address mail will actually go to, when that is
            fixed and known - the test-mode recipient. SMTP names it in the
            throwaway RCPT TO; Amazon SES needs it because while the account
            is in the sandbox the recipient must be a verified identity too,
            so without it a test-mode setup reports a sandbox failure it would
            not actually hit.

    Returns:
        The outcome; never raises.
    """
    from shared import mail_sender
    from shared.smtp_sender import SenderRejectedError

    try:
        mail_sender.verify(smtp_config, probe_recipient)
    except SenderRejectedError as exc:
        return ProbeResult(kind=KIND_SMTP, ok=False, error=str(exc), sender_rejected=True)
    except Exception as exc:
        logger.warning(f"SMTP probe failed: {exc}")
        return ProbeResult(kind=KIND_SMTP, ok=False, error=_reason(exc))
    return ProbeResult(kind=KIND_SMTP, ok=True)


def probe_imap(account: Optional[Any]) -> ProbeResult:
    """Log in to the reply mailbox and describe what a scan would read.

    Args:
        account: ``shared.reply_mailbox.MailboxAccount``, or None when nothing
            can be opened - which is itself a result, not an error to raise.

    Returns:
        The outcome; never raises.
    """
    from workers.reply_scanner import probe_mailbox

    if account is None:
        return ProbeResult(
            kind=KIND_IMAP, ok=False,
            error="reply mailbox not set up: IMAP server, user or password missing",
        )
    try:
        info = probe_mailbox(account)
    except Exception as exc:
        logger.warning(f"IMAP probe failed: {exc}")
        return ProbeResult(kind=KIND_IMAP, ok=False, error=_reason(exc))
    return ProbeResult(kind=KIND_IMAP, ok=True, info=info)
