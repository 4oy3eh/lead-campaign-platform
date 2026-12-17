#!/usr/bin/env python3
"""Bounce (NDR / DSN) parser for bounce-based email verification.

Pure logic, no I/O. Given a raw bounce email (the Non-Delivery Report a junk
SMTP relay receives when a probe could not be delivered), determine:

  * whether the message is a bounce at all,
  * which probe it refers to (via the ``X-Probe-Token`` header echoed in the
    embedded original message, falling back to the failed recipient address),
  * whether the failure is *hard* (5.x.x — mailbox does not exist) or *soft*
    (4.x.x — temporary, retry later).

Verdict semantics for the caller (see :mod:`enrichment.email_guess_finder`):
    hard bounce  → candidate address does NOT exist
    soft bounce  → inconclusive; keep waiting / retry
    no bounce    → candidate is treated as existing once the wait window elapses

Standards: RFC 3464 (DSN) defines the ``multipart/report;
report-type=delivery-status`` structure with a ``message/delivery-status``
part carrying ``Action:`` / ``Status:`` / ``Final-Recipient:`` fields. Many
real-world relays send non-standard, human-readable bounces instead, so a
keyword/regex fallback is also provided.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from email.message import Message

# DSN status code, e.g. "5.1.1" — first digit class drives hard/soft.
_STATUS_RE = re.compile(r"\b([245])\.\d{1,3}\.\d{1,3}\b")

# Probe token header injected into every probe email.
PROBE_TOKEN_HEADER = "X-Probe-Token"

# Human-readable hard-failure phrases for the non-DSN fallback path.
_HARD_PHRASES = re.compile(
    r"(user unknown|no such user|does not exist|doesn't exist|unknown user|"
    r"mailbox unavailable|mailbox not found|recipient (?:address )?rejected|"
    r"no mailbox|invalid recipient|address rejected|account.*disabled|"
    r"550[ -]|554[ -]|5\.1\.[01])",
    re.IGNORECASE,
)

# Human-readable soft-failure phrases (temporary).
_SOFT_PHRASES = re.compile(
    r"(temporar|try again|greylist|rate limit|over quota|mailbox full|"
    r"deferred|450[ -]|451[ -]|452[ -]|4\.\d\.\d)",
    re.IGNORECASE,
)

# Subjects/senders typical of bounce notifications.
_BOUNCE_SENDER_RE = re.compile(
    r"(mailer-daemon|postmaster|mail delivery|delivery (?:status|subsystem)|"
    r"returned mail|undeliverable|delivery failure)",
    re.IGNORECASE,
)

_FINAL_RECIPIENT_RE = re.compile(
    r"(?:Final|Original)-Recipient:\s*(?:rfc822;)?\s*([^\s<>]+@[^\s<>]+)",
    re.IGNORECASE,
)

# Fallback: an angle-bracketed address in a human-readable bounce body.
_ANGLE_ADDR_RE = re.compile(r"<([^\s<>@]+@[^\s<>@]+\.[^\s<>@]+)>")


@dataclass
class BounceInfo:
    """Result of parsing one email as a potential bounce.

    Attributes:
        is_bounce: True if the message looks like a delivery failure notice.
        token: The probe token recovered from the embedded original message,
            or None if not found.
        failed_recipient: The address that failed, or None if not extractable.
        is_hard: True for a permanent 5.x.x failure (address does not exist),
            False for a soft 4.x.x failure. Only meaningful when is_bounce.
        status: The raw DSN status code (e.g. "5.1.1") if found, else "".
    """

    is_bounce: bool
    token: str | None = None
    failed_recipient: str | None = None
    is_hard: bool = False
    status: str = ""


def _walk_text(msg: Message) -> str:
    """Concatenate the decoded text of all parts for keyword scanning.

    Args:
        msg: A parsed email message.

    Returns:
        A single string with the text of every text/* and message/* part.
    """
    chunks: list[str] = []
    for part in msg.walk():
        ctype = part.get_content_type()
        if not (ctype.startswith("text/") or ctype.startswith("message/")):
            continue
        try:
            payload = part.get_payload(decode=True)
        except Exception:
            payload = None
        if payload:
            chunks.append(payload.decode("utf-8", errors="replace"))
            continue
        # message/delivery-status and message/rfc822 hold sub-Message objects,
        # not a decodable string. The DSN status fields (Status:, Action:,
        # Final-Recipient:) live in those sub-message headers, so serialise them.
        sub = part.get_payload()
        if isinstance(sub, str):
            chunks.append(sub)
        elif isinstance(sub, list):
            for item in sub:
                if isinstance(item, Message):
                    chunks.append(item.as_string())
    # Always include top-level headers too (Subject/From live here).
    chunks.append(str(msg.get("Subject", "")))
    chunks.append(str(msg.get("From", "")))
    return "\n".join(chunks)


def _extract_token(msg: Message, full_text: str) -> str | None:
    """Recover the probe token from the bounce.

    Tries the structured embedded original message first (an
    ``X-Probe-Token`` header), then a loose regex over the full text.

    Args:
        msg: Parsed bounce message.
        full_text: Pre-flattened text of all parts.

    Returns:
        The token string, or None.
    """
    # Structured: the original message is embedded as message/rfc822 and its
    # headers (including our custom one) are accessible on the sub-message.
    for part in msg.walk():
        if part.get_content_type() == "message/rfc822":
            for sub in part.get_payload():
                if isinstance(sub, Message):
                    tok = sub.get(PROBE_TOKEN_HEADER)
                    if tok:
                        return tok.strip()
    # Top-level (some relays copy the header onto the bounce itself).
    tok = msg.get(PROBE_TOKEN_HEADER)
    if tok:
        return tok.strip()
    # Loose fallback: "X-Probe-Token: <token>" anywhere in the flattened text.
    m = re.search(
        rf"{re.escape(PROBE_TOKEN_HEADER)}:\s*(\S+)", full_text, re.IGNORECASE
    )
    return m.group(1).strip() if m else None


def parse_bounce(msg: Message) -> BounceInfo:
    """Classify an email as a bounce and extract probe-matching details.

    Args:
        msg: A parsed :class:`email.message.Message` (e.g. from
            ``email.message_from_bytes``).

    Returns:
        A :class:`BounceInfo`. ``is_bounce`` is False when the message does not
        look like a delivery-failure notice.
    """
    content_type = msg.get_content_type()
    from_header = str(msg.get("From", ""))
    subject = str(msg.get("Subject", ""))
    full_text = _walk_text(msg)

    is_dsn = (
        content_type == "multipart/report"
        and "delivery-status" in str(msg.get("Content-Type", "")).lower()
    )
    looks_like_bounce = (
        is_dsn
        or bool(_BOUNCE_SENDER_RE.search(from_header))
        or bool(_BOUNCE_SENDER_RE.search(subject))
    )
    if not looks_like_bounce:
        return BounceInfo(is_bounce=False)

    token = _extract_token(msg, full_text)

    recipient_match = _FINAL_RECIPIENT_RE.search(full_text)
    if recipient_match:
        failed_recipient = recipient_match.group(1).strip().lower()
    else:
        # Human-readable bounces list the address in angle brackets. Skip the
        # bounce's own envelope sender (mailer-daemon/postmaster) if it appears.
        failed_recipient = None
        for addr in _ANGLE_ADDR_RE.findall(full_text):
            low = addr.strip().lower()
            if not _BOUNCE_SENDER_RE.search(low):
                failed_recipient = low
                break

    # Hard vs soft: prefer the structured DSN status class, then phrases.
    status = ""
    is_hard = False
    status_match = _STATUS_RE.search(full_text)
    if status_match:
        status = status_match.group(0)
        is_hard = status.startswith("5")
    elif _HARD_PHRASES.search(full_text) and not _SOFT_PHRASES.search(full_text):
        is_hard = True
    elif _SOFT_PHRASES.search(full_text):
        is_hard = False
    else:
        # A bounce we can't classify — treat as soft so we don't wrongly
        # declare a mailbox non-existent on ambiguous evidence.
        is_hard = False

    return BounceInfo(
        is_bounce=True,
        token=token,
        failed_recipient=failed_recipient,
        is_hard=is_hard,
        status=status,
    )
