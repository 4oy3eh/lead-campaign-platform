#!/usr/bin/env python3
"""Reply detection over IMAP — the one implementation every caller shares.

The manual "Check replies" button (IMAPWorker), the manual followup sender
(FollowupSendWorker) and the scheduled followup (FollowupScheduledWorker) all
ask the same question: which of these sent emails has the recipient answered?
They used to answer it with two diverging copies of the logic, and a reply one
copy found could be missed by the other. This module is plain Python (no Qt),
so it can be unit-tested without a mailbox.

It owns BOTH ends of the reply protocol: :func:`hidden_ref_html` writes the
marker into every outgoing mail, :class:`ReplyMatcher` reads it back out of
the answer.

What a scan does:

1. Log in to the mailbox that RECEIVES the replies. WHICH mailbox that is, is
   not this module's question: :mod:`shared.reply_mailbox` answers it once and
   hands over a ``MailboxAccount``. This module only opens what it is given.
2. Open every selectable folder READ-ONLY (EXAMINE): a reply the customer
   already moved into a subfolder or deleted into the trash is still a reply,
   and a check must never mark the customer's mail as read. On Gmail the
   ``\\All`` folder already holds every label, so it is scanned together with
   spam and trash instead of each label.
3. Fetch the relevant header fields in batches with ``BODY.PEEK`` (no
   ``\\Seen`` flag, no per-message round trip, no silent 1000-message cap).
4. Match each message against the pending records:
   - messages that ARE ours are skipped — recognised by their own Message-ID
     first (a BCC monitoring copy stays ours even when a forwarder rewrote
     its From) and by a From of ours second;
   - bounces (multipart/report, MAILER-DAEMON, X-Failed-Recipients) are not
     replies: the recipient never saw the mail, so the record keeps its
     status instead of being filed as "answered";
   - automated replies (RFC 3834 ``Auto-Submitted``, ``Precedence``,
     ``X-Autoreply``) are skipped;
   - In-Reply-To, then References, match a stored Message-ID exactly;
   - a reply-prefixed subject (``Re:``, ``AW:``, ``Antw:`` …) from a recipient
     address addressed to us;
   - a NEW mail from exactly the address we wrote to, addressed to us and
     dated on or after our send — people answer by composing a fresh message
     ("anbei, wie besprochen …") as often as by pressing Reply. Mailing-list
     mail and anything older than our own mail is not that;
   - finally the hidden ``Ref:`` token: every message that is none of the
     above gets its body read, and the token our own mail carried comes back
     quoted in the answer. That is the only signal that survives a reply from
     a colleague's address, a subject a ticket system rewrote and a client
     that drops In-Reply-To.
5. Whatever matched marks not just that one record but every pending record
   of the same firm, the same address or the same company mail domain: a firm
   that answered has answered, and its other open mails must not produce a
   followup either. One firm is regularly stored as two companies, one per
   contact person; the domain is what still ties them together.

A scan that cannot complete raises :class:`ReplyCheckError`. Callers that
send followups treat that as "do not send" — a followup to someone who has
already answered is the failure this module exists to prevent.
"""

from __future__ import annotations

import email
import email.utils
import imaplib
import logging
import re
import ssl
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from email.header import decode_header
from pathlib import Path
from typing import TYPE_CHECKING, Callable, Iterable, Optional

from shared.org_key import email_domain

if TYPE_CHECKING:  # pragma: no cover - typing only
    from shared.reply_mailbox import MailboxAccount

logger = logging.getLogger(__name__)

_EN_MONTHS = ('Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun',
              'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec')

#: Marker every outgoing mail carries, holding the Message-ID this app
#: generated for it.
#:
#: Amazon SES overwrites the real ``Message-ID`` header with a value of its own
#: (AWS documents this, alongside ``Date``), which makes the id we persisted
#: something that never appeared on the wire. Without this marker our own
#: monitoring copies stop being recognisable as ours the moment that backend is
#: switched on — and a followup, which quotes the first mail's ``In-Reply-To``,
#: then looks exactly like the firm's answer. Custom ``X-`` headers SES passes
#: through untouched.
MAIL_ID_HEADER = 'X-LCP-Mail-ID'

# Header fields needed for matching — fetched instead of the full header.
_HEADER_FIELDS = (
    'FROM TO CC SUBJECT DATE IN-REPLY-TO REFERENCES MESSAGE-ID '
    'AUTO-SUBMITTED PRECEDENCE X-AUTOREPLY X-AUTO-REPLY X-AUTORESPOND '
    'LIST-ID LIST-UNSUBSCRIBE '
    'CONTENT-TYPE RETURN-PATH X-FAILED-RECIPIENTS X-LCP-MAIL-ID'
)

#: How many different firms may share one mail domain and still be treated as
#: one organisation when a reply arrives. Two or three contacts of one company
#: are routinely stored as separate companies; a domain shared by more than
#: this is a chain, a franchise or an association whose branches each answer
#: for themselves, and one branch's reply must not silence all the others.
_DOMAIN_SIBLING_LIMIT = 5
_FETCH_BATCH = 200

# Body pass: how much of a candidate message is read, how many per round trip
# and how many per folder at most. 64 KiB reaches far past the quote block of
# a normal business reply; the batch keeps the round trips down without
# pulling megabytes into memory at once.
_BODY_FETCH_BYTES = 65536
_BODY_BATCH = 20
_BODY_SCAN_LIMIT = 1500

# Reply prefixes of common mail clients: English/German/Dutch (Re, AW, Antw,
# Antwort), Scandinavian (SV), Finnish (VS), Polish (Odp), Italian (Rif, R),
# Portuguese/Spanish (Res). Forward prefixes (WG, FW) are deliberately absent.
_REPLY_PREFIX_RE = re.compile(
    r'^\s*(?:re|aw|antw|antwort|sv|vs|odp|rif|res|r)\s*(?:\[\d+\]|\(\d+\))?\s*:',
    re.IGNORECASE,
)

# LIST response: (\Flags) "delim" name
_LIST_RE = re.compile(r'^\((?P<flags>[^)]*)\)\s+(?P<delim>"(?:[^"\\]|\\.)*"|NIL)\s+(?P<name>.+)$')
_UID_RE = re.compile(rb'UID\s+(\d+)', re.IGNORECASE)
_MSGID_TOKEN_RE = re.compile(r'<([^<>\s]+)>')

# The hidden marker, and the bare token on its own. Both are searched: a mail
# client may drop the label while quoting, but the token itself — the local
# part of our Message-ID, three long digit groups — is distinctive enough to
# stand alone and cannot collide with a number written by a person.
_BODY_REF_RE = re.compile(r'Ref:\s*([\d.]+)', re.IGNORECASE)
_BODY_TOKEN_RE = re.compile(r'\b\d{6,}\.\d+\.\d+\b')
# Quoted-printable soft line breaks split the token across lines.
_QP_SOFT_BREAK_RE = re.compile(r'=\r?\n')

# Fixed phrases servers put in the subject of absence notices that arrive
# without RFC 3834 headers. Kept narrow: a reply written by a person must never
# be dropped because of a word in its subject.
_AUTO_SUBJECT_PHRASES = (
    'automatische antwort', 'automatic reply', 'out of office',
    'abwesenheitsnotiz', 'abwesenheitsmeldung', 'autoreply', 'auto-reply',
)

# Local parts that only a mail system sends from.
_BOUNCE_SENDERS = (
    'mailer-daemon', 'mailerdaemon', 'mail-daemon', 'postmaster',
    'bounce', 'bounces', 'bounce-daemon',
)
_BOUNCE_SUBJECT_PHRASES = (
    'undelivered mail returned to sender', 'mail delivery failed',
    'delivery status notification (failure)', 'undeliverable:',
    'unzustellbar', 'nachricht konnte nicht zugestellt werden',
    'returned mail:', 'delivery has failed',
)

# Folders that can only hold our own mail — skipped as an optimisation (the
# own-address filter would drop their messages anyway).
_SKIP_FLAGS = {'\\noselect', '\\nonexistent', '\\sent', '\\drafts'}


class ReplyCheckError(Exception):
    """The reply check could not be completed (connection, login, search)."""


# ── the reply marker: written into our mail, read back out of the answer ──


def reply_token(message_id: str) -> str:
    """Return the token that identifies one sent mail inside a reply's body.

    The token is the local part of our own Message-ID — already unique, and
    already stored in ``emails_sent.smtp_message_id``, so nothing new has to
    be persisted for a reply to be traced back to its record.

    Args:
        message_id: The Message-ID the mail went out with (with or without
            angle brackets).

    Returns:
        The token, or '' when *message_id* is empty.
    """
    return normalize_message_id(message_id).split('@')[0]


def hidden_ref_html(*message_ids: str) -> str:
    """Return the invisible marker to append to an outgoing HTML body.

    Replies quote the mail they answer, so the marker comes back in the
    answer's body. That is what makes a reply identifiable when the client
    dropped In-Reply-To, the person answered from a different address or a
    ticket system rewrote the subject — the cases where every header-based
    signal fails at once.

    It is invisible in several independent ways because mail clients disagree
    about which CSS they keep when quoting; the recipient never sees it.

    Args:
        *message_ids: Message-IDs to encode (the mail's own, and for a
            followup also the first mail's, so a reply to either resolves).

    Returns:
        An HTML fragment, or '' when no usable Message-ID was given.
    """
    tokens = [t for t in (reply_token(mid) for mid in message_ids if mid) if t]
    if not tokens:
        return ''
    return (
        '<span style="display:none;font-size:0;line-height:0;color:transparent;'
        'max-height:0;overflow:hidden">'
        + ' '.join(f'Ref: {t}' for t in dict.fromkeys(tokens))
        + '</span>'
    )


def body_tokens(text: str) -> list[str]:
    """Extract every reply token quoted in *text* (labelled or bare)."""
    if not text:
        return []
    found: list[str] = []
    for match in _BODY_REF_RE.finditer(text):
        found.append(match.group(1).strip().lower())
    for match in _BODY_TOKEN_RE.finditer(text):
        found.append(match.group(0).strip().lower())
    return list(dict.fromkeys(t for t in found if t))


def is_reply_subject(subject: str) -> bool:
    """True when *subject* starts with a reply prefix (Re:, AW:, Antw: …)."""
    return bool(_REPLY_PREFIX_RE.match(subject or ''))


def normalize_message_id(raw: str) -> str:
    """Return a Message-ID without whitespace/angle brackets, lower-cased."""
    return (raw or '').strip().strip('<>').strip().lower()


def message_id_tokens(header_value: str) -> list[str]:
    """Extract every ``<…>`` Message-ID token from In-Reply-To/References.

    Falls back to the whole value when a client wrote the ID without angle
    brackets (seen in the wild for In-Reply-To).
    """
    value = header_value or ''
    tokens = [normalize_message_id(t) for t in _MSGID_TOKEN_RE.findall(value)]
    if not tokens and value.strip() and ' ' not in value.strip():
        tokens = [normalize_message_id(value)]
    return [t for t in tokens if t]


def is_bounce(msg: email.message.Message) -> bool:
    """True for a delivery report — the mail never reached a human.

    A bounce quotes the failed message, so it carries our Message-ID in
    References and used to be counted as the recipient's reply: the firm was
    filed as "in conversation", got no followup and turned up in the stats as
    an answer. Nothing about it is an answer.
    """
    content_type = (msg.get('Content-Type') or '').lower()
    if 'multipart/report' in content_type or 'message/delivery-status' in content_type:
        return True
    if (msg.get('X-Failed-Recipients') or '').strip():
        return True
    sender = email.utils.parseaddr(decode_mime_header(msg.get('From', '')))[1].lower()
    if sender.split('@')[0] in _BOUNCE_SENDERS:
        return True
    subject = decode_mime_header(msg.get('Subject', '')).lower()
    return any(phrase in subject for phrase in _BOUNCE_SUBJECT_PHRASES)


def is_auto_reply(msg: email.message.Message) -> bool:
    """True for automated responses (out-of-office, vacation, list mail).

    ``X-Auto-Response-Suppress`` is deliberately NOT a signal: it asks the
    *receiver* not to auto-reply, and ticket systems and CRMs put it on
    replies written by people. Subjects are checked only for the fixed
    phrases mail servers put on absence notices.
    """
    auto_submitted = (msg.get('Auto-Submitted') or '').strip().lower()
    if auto_submitted and auto_submitted != 'no':
        return True
    precedence = (msg.get('Precedence') or '').strip().lower()
    if precedence in ('auto-reply', 'auto_reply', 'bulk', 'junk', 'list'):
        return True
    for header in ('X-Autoreply', 'X-Auto-Reply', 'X-Autorespond'):
        value = (msg.get(header) or '').strip().lower()
        if value and value not in ('no', 'false', '0'):
            return True
    if (msg.get('Return-Path') or '').strip() in ('<>', '<postmaster>'):
        # The null sender: reserved for mail nobody is meant to answer.
        return True
    subject = decode_mime_header(msg.get('Subject', '')).lower()
    return any(phrase in subject for phrase in _AUTO_SUBJECT_PHRASES)


def is_list_mail(msg: email.message.Message) -> bool:
    """True for newsletter / mailing-list mail (RFC 2369, RFC 2919 headers).

    Only consulted for a message that is neither threaded nor reply-prefixed:
    a newsletter the firm sends from the address we wrote to is not its answer.
    """
    return bool(
        (msg.get('List-Id') or '').strip()
        or (msg.get('List-Unsubscribe') or '').strip()
    )


def message_date(msg: email.message.Message) -> Optional[date]:
    """The day *msg* was written, or None when its Date header is unusable."""
    try:
        return email.utils.parsedate_to_datetime(msg.get('Date', '')).date()
    except (TypeError, ValueError, IndexError):
        return None


def decode_mime_header(value: str) -> str:
    """Decode RFC 2047 encoded-words; returns the raw value on failure."""
    try:
        parts = []
        for part, charset in decode_header(value or ''):
            if isinstance(part, bytes):
                parts.append(part.decode(charset or 'utf-8', errors='ignore'))
            else:
                parts.append(part)
        return ''.join(parts)
    except Exception:
        return value or ''


def imap_since(value: date) -> str:
    """Format a date for IMAP SEARCH SINCE (locale-independent)."""
    return f"{value.day:02d}-{_EN_MONTHS[value.month - 1]}-{value.year}"


def message_body_text(raw: bytes) -> str:
    """Return the readable text of a (possibly truncated) fetched message.

    The body pass fetches only the first bytes of a message, so the MIME tree
    may end mid-part. Every text part that still decodes is used, and the raw
    bytes are appended as a fallback with quoted-printable soft breaks undone
    — without that a token split across two lines by the sender's client
    would not be found.

    Args:
        raw: Bytes as fetched with ``BODY.PEEK[]<0.n>``.

    Returns:
        Concatenated text to search for reply tokens.
    """
    chunks: list[str] = []
    try:
        msg = email.message_from_bytes(raw)
        for part in msg.walk():
            if part.get_content_maintype() != 'text':
                continue
            try:
                payload = part.get_payload(decode=True)
            except Exception:
                payload = None
            if isinstance(payload, bytes) and payload:
                charset = part.get_content_charset() or 'utf-8'
                chunks.append(payload.decode(charset, errors='ignore'))
    except Exception as exc:
        logger.debug(f"Body could not be parsed as MIME: {exc}")
    chunks.append(_QP_SOFT_BREAK_RE.sub('', raw.decode('utf-8', errors='ignore')))
    return '\n'.join(chunks)


def _iter_fetch(fetched: Optional[list]) -> Iterable[tuple[Optional[bytes], bytes]]:
    """Yield ``(uid, payload_bytes)`` from an imaplib FETCH response.

    Each message arrives as a ``(prefix, literal)`` tuple followed by a closing
    bytes item. Servers put ``UID n`` either in the prefix or — after the
    literal — in that closing item, so both are searched.
    """
    items = list(fetched or [])
    for index, item in enumerate(items):
        if not isinstance(item, tuple) or len(item) < 2:
            continue
        found = _UID_RE.search(item[0] or b'')
        if found is None and index + 1 < len(items) and isinstance(items[index + 1], bytes):
            found = _UID_RE.search(items[index + 1])
        yield (found.group(1) if found else None), (item[1] or b'')


def _to_date(value) -> Optional[date]:
    """Coerce a DB ``sent_at`` (datetime / date / ISO string) into a date."""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    try:
        return datetime.fromisoformat(str(value)[:19]).date()
    except ValueError:
        return None


def record_date(rec: dict) -> Optional[date]:
    """The day this record's FIRST mail went out.

    ``mark_followup_sent`` moves ``sent_at`` to the followup's time, so a
    record that already got one would otherwise narrow the search window to
    after the followup and make an older, missed reply unfindable for good.
    ``first_sent_at`` keeps the original day; older rows fall back to it.
    """
    return _to_date(rec.get('first_sent_at')) or _to_date(rec.get('sent_at'))


class ReplyMatcher:
    """Match mailbox messages against pending ``emails_sent`` records.

    Pure logic — no IMAP. Records need ``id``, ``recipient_email``,
    ``smtp_message_id`` and optionally ``company_id`` / ``followup_message_id``
    / ``profile_name``.

    **Records may come from more than one profile at a time.** One mailbox
    serves every profile whose firm addresses forward into it — about a hundred
    of them for this customer — so a single scan of it is matched against the
    pending rows of all of them.

    A record's IDENTITY is therefore ``(profile_name, id)`` and never ``id``
    alone (:meth:`record_key`): ``emails_sent_<profile>`` tables each have their
    own ``SERIAL``, so id 5 exists in dozens of them, and de-duplicating by id
    would silently merge two different firms' rows into one.

    The LOOKUPS stay unscoped on purpose. A message arriving in a shared mailbox
    says nothing about which profile it answers, so the matcher must be able to
    find a record by address or Message-ID whatever profile it sits in.

    Args:
        pending: Records still waiting for an answer (status sent_1/sent_2).
        own: Addresses that count as "us" (see :func:`own_addresses`).
    """

    def __init__(self, pending: Iterable[dict], own: set[str]) -> None:
        self.own = {a.lower() for a in own if a}
        self.own_message_ids: set[str] = set()
        self.by_message_id: dict[str, dict] = {}
        self.by_address: dict[str, list[dict]] = {}
        self.by_company: dict[object, list[dict]] = {}
        self.by_ref_token: dict[str, dict] = {}
        self.by_domain: dict[str, list[dict]] = {}
        self.domains: set[str] = set()
        for rec in pending:
            for raw in (rec.get('smtp_message_id'), rec.get('followup_message_id')):
                key = normalize_message_id(raw or '')
                if not key:
                    continue
                self.by_message_id[key] = rec
                self.own_message_ids.add(key)
                token = key.split('@')[0]
                if token:
                    self.by_ref_token[token] = rec
            address = (rec.get('recipient_email') or '').strip().lower()
            if address:
                self.by_address.setdefault(address, []).append(rec)
                if '@' in address:
                    self.domains.add(address.split('@')[-1])
                # '' for freemail: two firms on gmx.de are not one firm.
                domain = email_domain(address)
                if domain:
                    self.by_domain.setdefault(domain, []).append(rec)
            company = rec.get('company_id')
            if company is not None:
                self.by_company.setdefault(company, []).append(rec)
        # A domain many firms share (chain, franchise, association) links
        # nobody: each branch answers for itself.
        for domain in list(self.by_domain):
            firms = {
                rec.get('company_id') if rec.get('company_id') is not None
                else (rec.get('recipient_email') or '').strip().lower()
                for rec in self.by_domain[domain]
            }
            if len(firms) > _DOMAIN_SIBLING_LIMIT:
                del self.by_domain[domain]

    # ── identity ──────────────────────────────────────────────────────────

    @staticmethod
    def record_scope(rec: dict) -> str:
        """Which profile's table a record belongs to ('' when unscoped).

        A scan driven by one profile passes rows that all share it, so the
        scope is constant and every key behaves exactly as before.
        """
        return str(rec.get('profile_name') or '')

    @classmethod
    def record_key(cls, rec: dict) -> tuple:
        """A record's identity across profiles: ``(profile, id)``.

        ``id`` alone is not unique. ``emails_sent_<profile>`` tables each carry
        their own ``SERIAL``, and a shared mailbox is scanned against all of
        them at once.
        """
        return (cls.record_scope(rec), rec.get('id'))

    # ── grouping ──────────────────────────────────────────────────────────

    def siblings(self, rec: dict, by_domain: bool = True) -> list[dict]:
        """Every pending record the answer to *rec* also answers.

        One firm can sit in the table several times — mailed again in a later
        campaign, or reachable under two addresses. A threaded reply names
        exactly one of those rows, and marking only that one used to leave the
        others at ``sent_1``, so a firm that had just answered still got one
        followup per remaining row.

        Args:
            rec: The record the incoming message was matched to.
            by_domain: Also include rows on the same company mail domain. True
                for an answer; False for a delivery report, because one dead
                mailbox says nothing about a colleague's.

        Rows of OTHER profiles are included too, when the scan covers several
        (one mailbox, many profiles). That is deliberate: the same firm answered
        the same person, and a followup from another of the customer's brands to
        someone who just replied is exactly the impression this whole check
        exists to avoid. De-duplication is by ``record_key``, never by ``id``
        alone — see the class docstring.

        Rows on the same company mail domain are included as well. Live data
        (2026-10-07): ``bettina.muster@team-beispiel.example`` answered "ich gebe
        das an Herrn Exempel weiter", and ``Peter.Exempel@`` of the same
        firm — stored as a different company — stayed at ``sent_1``. Freemail
        domains never link, and neither does a domain shared by more than
        ``_DOMAIN_SIBLING_LIMIT`` firms.

        Returns:
            *rec* plus every pending record with the same company, the same
            recipient address or the same company mail domain, de-duplicated
            across profiles.
        """
        out: dict[tuple, dict] = {self.record_key(rec): rec}
        address = (rec.get('recipient_email') or '').strip().lower()
        for other in self.by_address.get(address, []):
            out.setdefault(self.record_key(other), other)
        company = rec.get('company_id')
        if company is not None:
            for other in self.by_company.get(company, []):
                out.setdefault(self.record_key(other), other)
        if by_domain:
            for other in self.by_domain.get(email_domain(address), []):
                out.setdefault(self.record_key(other), other)
        return list(out.values())

    # ── classification ────────────────────────────────────────────────────

    def classify(self, msg: email.message.Message) -> tuple[str, list[dict]]:
        """Decide what *msg* is.

        Returns:
            ``(verdict, records)`` where verdict is one of ``own``, ``bounce``,
            ``auto``, ``reply`` (records non-empty), ``maybe`` (addressed to us
            with a reply subject but unmatched) or ``none``. ``maybe`` and
            ``none`` both go on to the body-token pass.

            ``reply`` comes from, in order: In-Reply-To / References, a
            reply-prefixed subject from a recipient address, or a new mail
            from a recipient address dated on or after our send.
        """
        if self._is_own(msg):
            return 'own', []
        if is_bounce(msg):
            return 'bounce', []
        if is_auto_reply(msg):
            return 'auto', []

        for header in ('In-Reply-To', 'References'):
            for token in message_id_tokens(msg.get(header, '')):
                rec = self.by_message_id.get(token)
                if rec is not None:
                    return 'reply', self.siblings(rec)

        if not self._addressed_to_us(msg):
            return 'none', []
        records = self.by_address.get(self._sender(msg), [])
        subject = decode_mime_header(msg.get('Subject', ''))
        if is_reply_subject(subject):
            if records:
                return 'reply', self.siblings(records[0])
            return 'maybe', []

        # A NEW mail from exactly the address we wrote to. Live data
        # (2026-10-09): "Projektskizze für das Netzwerktreffen — anbei
        # vorab ein Entwurf", no Re:, no quote, and the firm stayed at
        # sent_1. Two things keep this from closing rows it should not: list
        # mail is not an answer, and neither is a mail written BEFORE ours —
        # the scan window starts at the oldest pending row of the whole
        # mailbox, so a firm's old message would otherwise answer a campaign
        # that had not been sent yet.
        if records and not is_list_mail(msg):
            written = message_date(msg)
            if written is not None:
                for rec in records:
                    sent = record_date(rec)
                    if sent is not None and sent <= written:
                        return 'reply', self.siblings(rec)
        return 'none', []

    def body_priority(self, msg: email.message.Message) -> int:
        """Order for the body pass — lower is read first.

        Only matters when a mailbox holds more unknown messages than one scan
        reads; the likeliest answers are then looked at first.
        """
        if is_reply_subject(decode_mime_header(msg.get('Subject', ''))):
            return 0
        sender = self._sender(msg)
        domain = sender.split('@')[-1] if '@' in sender else ''
        if domain and domain in self.domains:
            return 1
        if self._addressed_to_us(msg):
            return 2
        return 3

    def match_body(self, body_text: str, by_domain: bool = True) -> list[dict]:
        """Records answered by a body carrying one of our reply tokens.

        Args:
            body_text: Text to search for a token.
            by_domain: Passed to :meth:`siblings`.
        """
        for token in body_tokens(body_text):
            rec = self.by_ref_token.get(token)
            if rec is not None:
                return self.siblings(rec, by_domain=by_domain)
        return []

    @staticmethod
    def _sender(msg: email.message.Message) -> str:
        return email.utils.parseaddr(decode_mime_header(msg.get('From', '')))[1].lower()

    def _is_own(self, msg: email.message.Message) -> bool:
        """True when this message is one WE sent.

        Three rungs, tried in this order:

        1. :data:`MAIL_ID_HEADER`, which every send writes. This is the only
           rung that survives Amazon SES, because SES replaces the Message-ID
           header with its own value.
        2. the Message-ID itself, which is ours on mail sent over SMTP.
        3. the From address.

        The two id rungs come before the address because a monitoring copy
        stays our own mail even when a forwarder rewrote its From into
        something unrecognisable, and our followup carries In-Reply-To of our
        first mail — exactly what a reply looks like.
        """
        for header in (MAIL_ID_HEADER, 'Message-ID'):
            own_id = normalize_message_id(msg.get(header, ''))
            if own_id and own_id in self.own_message_ids:
                return True
        sender = self._sender(msg)
        return bool(sender and sender in self.own)

    def _addressed_to_us(self, msg: email.message.Message) -> bool:
        if not self.own:
            return True
        recipients = email.utils.getaddresses(
            [decode_mime_header(msg.get(h, '')) for h in ('To', 'Cc')]
        )
        return any(addr.lower() in self.own for _name, addr in recipients)


@dataclass
class ScanResult:
    """Outcome of one reply scan.

    Attributes:
        matched: Records whose recipient answered (deduplicated by id).
        scanned: Messages inspected.
        stored: Messages stored in the scanned folders overall (any date).
        body_checked: Messages whose body was read for a reply token.
        folders: Folders scanned.
        failed_folders: Secondary folders that could not be read.
        skipped_own: Our own messages (Sent / BCC copies) ignored.
        skipped_auto: Automated replies ignored.
        skipped_bounce: Delivery reports seen. A HARD one whose firm could be
            identified is also in :attr:`bounced`; a soft (4.x.x) one never is,
            because a full mailbox or a greylisting relay says nothing about
            whether the address exists.
        capped_folders: Folders holding more candidates than one pass reads.
        folder_marks: ``{folder: (uidvalidity, since, highest_uid)}`` for every
            folder this pass read to the end. The caller advances the watermark
            from these, and only AFTER it has recorded the matches — a mark
            saved over an unrecorded reply hides it for good. A folder that was
            skipped, failed or capped is ABSENT, never present with a zero.
        unchanged_folders: Folders skipped because ``STATUS`` said no UID above
            the watermark exists — nothing arrived there since the last pass.
            These count as scanned, not as failed: the question was asked and
            the answer was "nothing new".
    """

    matched: list[dict] = field(default_factory=list)
    #: Rows whose address is permanently undeliverable. The caller records
    #: these; see ``matched`` for why the scanner does not write anything.
    bounced: list[dict] = field(default_factory=list)
    scanned: int = 0
    stored: int = 0
    body_checked: int = 0
    folders: list[str] = field(default_factory=list)
    failed_folders: list[str] = field(default_factory=list)
    skipped_own: int = 0
    skipped_auto: int = 0
    skipped_bounce: int = 0
    capped_folders: list[str] = field(default_factory=list)
    unchanged_folders: list[str] = field(default_factory=list)
    folder_marks: dict = field(default_factory=dict)

    @property
    def complete(self) -> bool:
        """True when every folder was read to the end."""
        return not self.failed_folders and not self.capped_folders

    def incomplete_reason(self) -> Optional[str]:
        """What the scan could not read, as one line — None when it was whole.

        A followup sender shows this instead of implying "nobody answered":
        the folders it lists may be exactly where the answer sits.
        """
        parts = []
        if self.failed_folders:
            parts.append(f"unreadable folder(s): {', '.join(self.failed_folders)}")
        if self.capped_folders:
            parts.append(f"too many new messages in: {', '.join(self.capped_folders)}")
        return "; ".join(parts) if parts else None


class ScanState:
    """Remembers how far each mailbox folder has already been scanned.

    A followup run scans the same mailbox again minutes after the last one.
    Without this, every scan re-reads (and re-downloads the bodies of) every
    message in the window; with it, only what arrived since the last COMPLETE
    pass is read.

    Safe by construction: a reply can only arrive after the mail it answers,
    and IMAP UIDs only ever grow, so a message below the watermark has already
    been classified once. The watermark is dropped when UIDVALIDITY changes
    (the server renumbered the folder) or when the current scan reaches
    further back in time than the one that set it (an older record became
    pending again), and it is never set for a pass that did not finish.

    Args:
        path: JSON file to persist to; None keeps the state in memory only
            (used by tests and by callers that want a full re-scan).
    """

    def __init__(self, path: Optional[Path | str] = None) -> None:
        self.path = Path(path) if path else None
        self._data: dict = {}
        self._dirty = False
        if self.path:
            try:
                from shared.atomic_io import read_json_resilient
                data, _status = read_json_resilient(self.path)
                if isinstance(data, dict):
                    self._data = data
            except Exception as exc:
                logger.debug(f"IMAP scan state unreadable ({exc}) — starting fresh")

    #: Where the state used to live: inside the package, which in a frozen
    #: build is ``_internal/`` and is REPLACED by every update. The watermark
    #: was therefore thrown away on every customer update, and each first scan
    #: after one re-read (and re-downloaded the bodies of) the whole window.
    _LEGACY_SUBPATH = ('cache', 'imap_scan_state.json')

    @classmethod
    def default_path(cls) -> Path:
        """The writable location of the state file, beside config.json."""
        from shared.paths import get_app_data_dir

        return get_app_data_dir() / 'cache' / 'imap_scan_state.json'

    @classmethod
    def default(cls) -> "ScanState":
        """State persisted in the application's data directory.

        Carries the old in-package file over once, so the first scan after an
        update does not re-read every message in the window. In development the
        two paths are the same directory, so this is a no-op there.
        """
        path = cls.default_path()
        legacy = Path(__file__).resolve().parent.parent.joinpath(*cls._LEGACY_SUBPATH)
        if legacy != path and legacy.exists() and not path.exists():
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(legacy.read_bytes())
                logger.info(f"IMAP scan state carried over from {legacy}")
            except Exception as exc:
                logger.debug(f"IMAP scan state could not be carried over: {exc}")
        return cls(path)

    @staticmethod
    def _key(settings: "MailboxAccount", folder: str) -> str:
        return f"{settings.host.lower()}|{settings.user.lower()}|{folder}"

    def watermark(
        self, settings: "MailboxAccount", folder: str,
        uidvalidity: Optional[int], since: date,
    ) -> int:
        """Highest UID already scanned in *folder*, or 0 when unusable."""
        if uidvalidity is None:
            return 0
        entry = self._data.get(self._key(settings, folder))
        if not isinstance(entry, dict) or entry.get('uidvalidity') != uidvalidity:
            return 0
        cached_since = _to_date(entry.get('since'))
        if cached_since is None or cached_since > since:
            # This scan looks further back than the one that set the mark.
            return 0
        try:
            return int(entry.get('uid') or 0)
        except (TypeError, ValueError):
            return 0

    def remember(
        self, settings: "MailboxAccount", folder: str,
        uidvalidity: Optional[int], since: date, highest_uid: int,
    ) -> None:
        """Record that *folder* is scanned up to *highest_uid*."""
        if uidvalidity is None or highest_uid <= 0:
            return
        key = self._key(settings, folder)
        entry = self._data.get(key)
        if (isinstance(entry, dict) and entry.get('uidvalidity') == uidvalidity
                and int(entry.get('uid') or 0) >= highest_uid):
            return
        self._data[key] = {
            'uidvalidity': uidvalidity,
            'uid': highest_uid,
            'since': since.isoformat(),
        }
        self._dirty = True

    def apply(self, settings: "MailboxAccount", marks: dict) -> None:
        """Advance the watermarks a completed pass reported.

        Called by the caller that RECORDED the pass's matches, once they are
        safe. Doing it inside the scan would mean saving a mark over a reply
        nobody has written down yet — and that UID never gets read again.

        Args:
            settings: The mailbox the marks belong to.
            marks: ``ScanResult.folder_marks``.
        """
        for folder, (uidvalidity, since, highest_uid) in (marks or {}).items():
            self.remember(settings, folder, uidvalidity, since, highest_uid)

    def save(self) -> None:
        """Persist the state; failures are logged, never raised."""
        if not self.path or not self._dirty:
            return
        try:
            from shared.atomic_io import write_json_atomic
            self.path.parent.mkdir(parents=True, exist_ok=True)
            write_json_atomic(self.path, self._data)
            self._dirty = False
        except Exception as exc:
            logger.debug(f"IMAP scan state could not be saved: {exc}")


def _open_imap(host: str, port: int, timeout: float) -> imaplib.IMAP4:
    """Open IMAP over TLS, checking the server's certificate.

    imaplib checks it only with a context that does; without one, anyone on
    the way could read the login and the mailbox.

    Raises:
        ssl.SSLCertVerificationError: The certificate is not one the system
            trusts, or not for *host*.
    """
    return imaplib.IMAP4_SSL(host, port, ssl_context=ssl.create_default_context(),
                             timeout=timeout)


def probe_mailbox(settings: "MailboxAccount", timeout: int = 20) -> dict:
    """Log in and describe the mailbox a reply check would read.

    For the "Test IMAP" button: shows the user which mailbox is actually
    checked, before a followup relies on it.

    Returns:
        ``{"folders": [...], "inbox_count": int, "total": int}`` — *total*
        counts messages in every folder a reply check would scan; 0 means
        the mailbox is unused and no reply arrives there.

    Raises:
        ReplyCheckError: Settings incomplete or login/INBOX failed.
    """
    if not settings.is_complete():
        raise ReplyCheckError("IMAP host, user or password missing")
    scanner = ReplyScanner(settings, set(), timeout=timeout, state=ScanState())
    imap = scanner._connect()

    def _count(folder: str) -> Optional[int]:
        status, data = imap.select(ReplyScanner._quote(folder), readonly=True)
        if status != 'OK':
            return None
        try:
            return int((data or [b'0'])[0] or 0)
        except (TypeError, ValueError):
            return 0

    try:
        folders = scanner._folders(imap)
        inbox_count = _count('INBOX')
        if inbox_count is None:
            raise ReplyCheckError("INBOX cannot be opened")
        total = inbox_count
        for folder in folders:
            if folder.upper() != 'INBOX':
                total += _count(folder) or 0
        return {"folders": folders, "inbox_count": inbox_count, "total": total}
    finally:
        try:
            imap.logout()
        except Exception:
            pass


class ReplyScanner:
    """Scan an IMAP mailbox for replies to pending records.

    Args:
        settings: ``shared.reply_mailbox.MailboxAccount`` to read.
        own: Addresses that count as "us".
        timeout: Socket timeout in seconds for connect and every command.
        is_stopped: Polled between batches; True aborts the scan.
        progress: Optional ``(current, total)`` callback.
        imap_factory: Test hook — builds the IMAP connection.
        state: Where the per-folder scan watermarks live. Defaults to the
            shared cache file; pass ``ScanState()`` for a full re-scan.
    """

    def __init__(
        self,
        settings: "MailboxAccount",
        own: set[str],
        timeout: int = 30,
        is_stopped: Callable[[], bool] = lambda: False,
        progress: Optional[Callable[[int, int], None]] = None,
        imap_factory: Optional[Callable[..., imaplib.IMAP4]] = None,
        state: Optional[ScanState] = None,
    ) -> None:
        self.settings = settings
        self.own = own
        self.timeout = timeout
        self.is_stopped = is_stopped
        self.progress = progress
        self._imap_factory = imap_factory or _open_imap
        self._state = state if state is not None else ScanState.default()

    # ── public ────────────────────────────────────────────────────────────

    def scan(self, pending: list[dict]) -> ScanResult:
        """Return which *pending* records have been answered.

        Raises:
            ReplyCheckError: Settings incomplete, connection/login failed, or
                the primary folder could not be searched.
        """
        result = ScanResult()
        if not pending:
            return result
        if not self.settings.is_complete():
            raise ReplyCheckError(
                "IMAP not configured (host, user or password missing) — "
                "replies cannot be checked"
            )
        matcher = ReplyMatcher(pending, self.own)
        since = self._since(pending)
        matched: dict = {}
        bounced: dict = {}
        imap = self._connect()
        try:
            folders = self._folders(imap)
            for index, folder in enumerate(folders):
                if self.is_stopped():
                    break
                primary = index == 0
                try:
                    self._scan_folder(imap, folder, since, matcher, matched,
                                      bounced, result)
                    result.folders.append(folder)
                except ReplyCheckError:
                    if primary:
                        raise
                    result.failed_folders.append(folder)
                except (imaplib.IMAP4.error, OSError) as exc:
                    if primary:
                        raise ReplyCheckError(f"IMAP folder {folder} unreadable: {exc}") from exc
                    logger.warning(f"IMAP folder {folder} skipped: {exc}")
                    result.failed_folders.append(folder)
            result.matched = list(matched.values())
            result.bounced = list(bounced.values())
        finally:
            try:
                imap.logout()
            except Exception:
                pass
            # Nothing is written here. The mark may only be persisted past
            # messages whose verdict has already been ACTED UPON, and acting on
            # a match is the caller's job: it writes 'in_process' after this
            # method returns. A mark saved over a match that was never recorded
            # puts that UID below the watermark for good, and the firm keeps
            # getting followups it already answered.
            #
            # This used to be worked around by saving only when a pass matched
            # nothing - which disabled the mechanism for exactly the passes it
            # was built for. The marks now go out in ScanResult.folder_marks and
            # workers.reply_check applies them once the records are safe.

        # An empty mailbox is NOT a misconfiguration, and used to raise here.
        # The customer's mailbox is emptied by whoever reads it: on 2026-09-21
        # it held nothing, two days later it held a reply, and its UID counter
        # stood at 224 with two messages left. Refusing it meant that the one
        # moment nobody had written yet became a hard error, and — because the
        # refusal came after a successful scan — a scan that was working.
        if result.folders and result.stored == 0:
            logger.info(
                f"Reply scan: {self.settings.user} holds no message in any folder — "
                f"nobody has written yet, or the mailbox has been emptied."
            )

        logger.info(
            f"Reply scan: {result.scanned} messages in {len(result.folders)} folder(s) "
            f"since {imap_since(since)} ({result.body_checked} bodies read"
            + (
                f", {len(result.unchanged_folders)} folder(s) unchanged"
                if result.unchanged_folders else ""
            )
            + f") → {len(result.matched)} replied, {len(result.bounced)} "
            + f"undeliverable (ignored: {result.skipped_own} own, "
            f"{result.skipped_auto} automatic, {result.skipped_bounce} bounced"
            + (f"; INCOMPLETE — {result.incomplete_reason()}" if not result.complete else "")
            + ")"
        )
        return result

    # ── connection / folders ──────────────────────────────────────────────

    def _connect(self) -> imaplib.IMAP4:
        s = self.settings
        try:
            imap = self._imap_factory(s.host, s.port, timeout=self.timeout)
            imap.login(s.user, s.password)
        except Exception as exc:
            raise ReplyCheckError(
                f"IMAP login failed for {s.user} on {s.host}:{s.port}: {exc}"
            ) from exc
        logger.info(f"IMAP connected to {s.host}:{s.port} as {s.user}")
        return imap

    def _folders(self, imap: imaplib.IMAP4) -> list[str]:
        """Folders to scan; the first one is primary (its failure is fatal)."""
        try:
            status, lines = imap.list()
        except Exception as exc:
            logger.warning(f"IMAP LIST failed ({exc}) — scanning INBOX only")
            return ['INBOX']
        if status != 'OK' or not lines:
            return ['INBOX']

        parsed: list[tuple[set[str], str]] = []
        for raw in lines:
            if not isinstance(raw, bytes):
                continue
            match = _LIST_RE.match(raw.decode('utf-8', errors='replace'))
            if not match:
                continue
            flags = {f.lower() for f in match.group('flags').split()}
            name = match.group('name').strip()
            if len(name) >= 2 and name.startswith('"') and name.endswith('"'):
                name = name[1:-1].replace('\\"', '"').replace('\\\\', '\\')
            parsed.append((flags, name))

        all_mail = next((name for flags, name in parsed if '\\all' in flags), None)
        if all_mail:
            # Gmail: \All holds every label; spam and trash are outside it.
            extra = [name for flags, name in parsed if flags & {'\\junk', '\\trash'}]
            return [all_mail] + [n for n in extra if n != all_mail]

        folders = ['INBOX']
        for flags, name in parsed:
            if flags & _SKIP_FLAGS:
                continue
            if name.upper() == 'INBOX':
                continue
            folders.append(name)
        return folders

    _STATUS_RE = re.compile(
        rb'(MESSAGES|UIDNEXT|UIDVALIDITY)\s+(\d+)', re.IGNORECASE
    )

    def _status(self, imap: imaplib.IMAP4, folder: str) -> Optional[dict]:
        """Ask one cheap question: has anything arrived in *folder*?

        ``STATUS`` needs no ``SELECT`` and transfers three numbers. It is the
        difference between a quiet pass costing one command per folder and
        costing a SELECT, a SEARCH and a FETCH round trip each.

        Returns:
            ``{"messages": int, "uidnext": int, "uidvalidity": int}`` for the
            keys the server returned, or None when STATUS is unavailable or
            unparseable — in which case the caller reads the folder as before.
        """
        try:
            status, data = imap.status(
                self._quote(folder), '(MESSAGES UIDNEXT UIDVALIDITY)'
            )
        except Exception as exc:
            logger.debug(f"STATUS {folder} unavailable ({exc}) — reading it")
            return None
        if status != 'OK' or not data:
            return None
        raw = data[0] if isinstance(data[0], bytes) else str(data[0]).encode()
        found = {
            key.decode().lower(): int(value)
            for key, value in self._STATUS_RE.findall(raw or b'')
        }
        return found or None

    @staticmethod
    def _quote(folder: str) -> str:
        """Quote a folder name for SELECT (names may contain spaces)."""
        return '"' + folder.replace('\\', '\\\\').replace('"', '\\"') + '"'

    @staticmethod
    def _uidvalidity(imap: imaplib.IMAP4) -> Optional[int]:
        """UIDVALIDITY of the selected folder, or None when unavailable.

        Without it the folder's UIDs cannot be trusted across scans, and the
        watermark cache stays switched off for that folder.
        """
        try:
            status, data = imap.response('UIDVALIDITY')
        except Exception:
            return None
        if status != 'UIDVALIDITY' or not data or not data[0]:
            return None
        try:
            return int(data[0])
        except (TypeError, ValueError):
            return None

    # ── scanning ──────────────────────────────────────────────────────────

    @staticmethod
    def _since(pending: list[dict]) -> date:
        """One day before the oldest pending send (clock/timezone slack)."""
        dates = [d for d in (record_date(r) for r in pending) if d]
        oldest = min(dates) if dates else date.today() - timedelta(days=60)
        return oldest - timedelta(days=1)

    def _scan_folder(
        self,
        imap: imaplib.IMAP4,
        folder: str,
        since: date,
        matcher: ReplyMatcher,
        matched: dict,
        bounced: dict,
        result: ScanResult,
    ) -> None:
        # Cheap pre-check: STATUS says whether a UID above the watermark can
        # even exist, without selecting the folder or searching it. A periodic
        # pass over a quiet mailbox stops here for every folder.
        probe = self._status(imap, folder)
        if probe is not None and probe.get('messages') == 0:
            # An empty folder cannot hold an answer. Worth its own case because
            # the customer's Junk/Trash/Archive are permanently empty and never
            # earn a watermark (there is no UID to remember), so without this
            # they were re-selected and re-searched on every single pass.
            result.unchanged_folders.append(folder)
            logger.debug(f"{folder}: empty — folder not opened")
            return
        if probe and 'uidnext' in probe:
            known = self._state.watermark(
                self.settings, folder, probe.get('uidvalidity'), since
            )
            if known and probe['uidnext'] <= known + 1:
                result.stored += probe.get('messages', 0)
                result.unchanged_folders.append(folder)
                logger.debug(
                    f"{folder}: UIDNEXT {probe['uidnext']} ≤ watermark {known} + 1 "
                    f"— nothing new, folder not opened"
                )
                return

        status, data = imap.select(self._quote(folder), readonly=True)
        if status != 'OK':
            raise ReplyCheckError(f"IMAP folder {folder} cannot be opened")
        try:
            result.stored += int((data or [b'0'])[0] or 0)
        except (TypeError, ValueError):
            result.stored += 1  # unknown count: do not claim the folder is empty

        uidvalidity = self._uidvalidity(imap)
        watermark = self._state.watermark(self.settings, folder, uidvalidity, since)

        # No charset argument: imaplib skips a None one, so the command is
        # the same as with the usual None placeholder.
        status, data = imap.uid('SEARCH', 'SINCE', imap_since(since))
        if status != 'OK':
            raise ReplyCheckError(f"IMAP search failed in {folder}")
        all_uids = data[0].split() if data and data[0] else []
        highest = max((self._uid_int(u) for u in all_uids), default=0)
        uids = [u for u in all_uids if self._uid_int(u) > watermark] if watermark else all_uids
        if watermark and len(uids) < len(all_uids):
            logger.debug(
                f"{folder}: {len(all_uids) - len(uids)} message(s) scanned before "
                f"(UID <= {watermark}) — reading {len(uids)} new one(s)"
            )
        total = len(uids)
        candidates: list[tuple[int, int, bytes]] = []
        # Bounces are decided on headers but READ as bodies: the failed
        # address and the DSN status code live in the message/delivery-status
        # part, which the header fetch does not bring back.
        bounce_uids: list[bytes] = []

        for start in range(0, total, _FETCH_BATCH):
            if self.is_stopped():
                return
            batch = uids[start:start + _FETCH_BATCH]
            status, fetched = imap.uid(
                'FETCH', b','.join(batch).decode(),
                f'(UID BODY.PEEK[HEADER.FIELDS ({_HEADER_FIELDS})])',
            )
            if status != 'OK':
                raise ReplyCheckError(f"IMAP fetch failed in {folder}")
            for uid, raw_headers in _iter_fetch(fetched):
                msg = email.message_from_bytes(raw_headers)
                result.scanned += 1
                verdict, records = matcher.classify(msg)
                if verdict == 'own':
                    result.skipped_own += 1
                elif verdict == 'auto':
                    result.skipped_auto += 1
                elif verdict == 'bounce':
                    result.skipped_bounce += 1
                    if uid:
                        bounce_uids.append(uid)
                elif verdict == 'reply':
                    self._remember(matched, records, folder, 'headers')
                elif uid:
                    # 'maybe' and 'none' both go to the body pass: the hidden
                    # token is the signal that survives a missing In-Reply-To,
                    # a rewritten subject and an answer from another address.
                    candidates.append((matcher.body_priority(msg), self._uid_int(uid), uid))
            if self.progress:
                self.progress(min(start + _FETCH_BATCH, total), total)

        self._bounce_pass(imap, folder, bounce_uids, matcher, bounced, result)
        capped = self._body_pass(imap, folder, candidates, matcher, matched, result)
        if self.is_stopped():
            return
        if capped:
            result.capped_folders.append(folder)
        elif uidvalidity is not None and highest > 0:
            # Handed to the caller, not written here: the caller records the
            # matches, and only it knows whether that succeeded.
            result.folder_marks[folder] = (uidvalidity, since, highest)

    def _bounce_pass(
        self,
        imap: imaplib.IMAP4,
        folder: str,
        uids: list,
        matcher: ReplyMatcher,
        bounced: dict,
        result: ScanResult,
    ) -> None:
        """Read the bounces found in the header pass and name the dead address.

        Only **hard** (5.x.x) failures are carried out of here. A soft bounce is
        a full mailbox or a greylisting relay and says nothing about whether the
        address exists; treating one as proof of death would retire a firm that
        is merely busy.

        Matching is by the same two keys a reply uses, in the same order: the
        hidden Ref token quoted back inside the returned original, then the
        failed recipient address. The token is the stronger one — a DSN may
        rewrite or omit the recipient, but it embeds our message.

        A bounce that cannot be read or matched is left alone: it still counted
        in ``skipped_bounce``, and guessing which firm it belonged to would
        retire the wrong one.

        Args:
            uids: UIDs the header pass classified as delivery reports.
            bounced: Accumulator, keyed like :meth:`_remember`.
        """
        if not uids:
            return

        for start in range(0, len(uids), _BODY_BATCH):
            if self.is_stopped():
                return
            batch = uids[start:start + _BODY_BATCH]
            try:
                status, fetched = imap.uid(
                    'FETCH', b','.join(batch).decode(),
                    f'(UID BODY.PEEK[]<0.{_BODY_FETCH_BYTES}>)',
                )
            except (imaplib.IMAP4.error, OSError) as exc:
                # Not fatal: the replies in this folder matter more than the
                # bounces, and the watermark logic is unchanged either way.
                logger.warning(f"{folder}: could not read bounce bodies: {exc}")
                return
            if status != 'OK':
                logger.warning(f"{folder}: could not read bounce bodies")
                return

            for _uid, raw in _iter_fetch(fetched):
                self._match_bounce(raw, folder, matcher, bounced)

    def _match_bounce(
        self, raw: bytes, folder: str, matcher: ReplyMatcher, bounced: dict
    ) -> None:
        """Parse one delivery report and remember the firm it condemns."""
        from enrichment.bounce_parser import parse_bounce

        try:
            info = parse_bounce(email.message_from_bytes(raw))
        except Exception as exc:
            logger.warning(f"{folder}: unreadable delivery report: {exc}")
            return
        if not info.is_bounce or not info.is_hard:
            return

        # A report quotes the whole message, so the token below finds the firm
        # whichever recipient failed. When it was our own monitoring copy the
        # firm got its mail, and retiring the row would cancel its follow-up.
        # Compared with our addresses and not with recipient_email: a firm that
        # forwards to a dead mailbox fails under an address we never wrote to.
        if (info.failed_recipient or "").lower() in matcher.own:
            logger.warning(
                f"{folder}: hard bounce for our own address "
                f"{info.failed_recipient} ({info.status or 'no status'}) — "
                f"no firm affected"
            )
            return

        # Not across the domain: this address is dead, the colleague's is not.
        records = matcher.match_body(message_body_text(raw), by_domain=False)
        how = 'hidden Ref token'
        if not records and info.failed_recipient:
            records = matcher.by_address.get(info.failed_recipient.lower(), [])
            how = 'failed recipient'
        if not records:
            logger.info(
                f"{folder}: hard bounce for "
                f"{info.failed_recipient or 'an unnamed address'} "
                f"({info.status or 'no status'}) — no pending row matches it"
            )
            return

        for rec in records:
            key = ReplyMatcher.record_key(rec)
            if key in bounced:
                continue
            rec = dict(rec, bounce_status=info.status,
                       bounce_recipient=info.failed_recipient or "")
            bounced[key] = rec
            logger.warning(
                f"Hard bounce in {folder} via {how}: "
                f"{rec.get('recipient_email')} ({info.status or '5.x.x'}) "
                f"— email_sent_id={rec.get('id')}"
            )

    def _body_pass(
        self,
        imap: imaplib.IMAP4,
        folder: str,
        candidates: list[tuple[int, int, bytes]],
        matcher: ReplyMatcher,
        matched: dict,
        result: ScanResult,
    ) -> bool:
        """Read candidate bodies and match the hidden reply token.

        Args:
            candidates: ``(priority, uid_number, uid_bytes)`` of every message
                the header pass could not decide.

        Returns:
            True when more candidates existed than one pass reads — the
            folder's watermark is then not advanced, so the rest is looked at
            again on the next scan instead of being skipped for good.
        """
        if not candidates:
            return False
        capped = len(candidates) > _BODY_SCAN_LIMIT
        if capped:
            logger.warning(
                f"{folder}: {len(candidates)} messages to read, limit is "
                f"{_BODY_SCAN_LIMIT} — the likeliest are checked first and the "
                f"rest on the next scan"
            )
        # Likeliest first, newest first within the same likelihood.
        ordered = sorted(candidates, key=lambda c: (c[0], -c[1]))[:_BODY_SCAN_LIMIT]
        uids = [uid for _prio, _num, uid in ordered]

        for start in range(0, len(uids), _BODY_BATCH):
            if self.is_stopped():
                return capped
            batch = uids[start:start + _BODY_BATCH]
            try:
                status, fetched = imap.uid(
                    'FETCH', b','.join(batch).decode(),
                    f'(UID BODY.PEEK[]<0.{_BODY_FETCH_BYTES}>)',
                )
            except (imaplib.IMAP4.error, OSError) as exc:
                raise ReplyCheckError(f"IMAP body fetch failed in {folder}: {exc}") from exc
            if status != 'OK':
                raise ReplyCheckError(f"IMAP body fetch failed in {folder}")
            for _uid, raw in _iter_fetch(fetched):
                result.body_checked += 1
                records = matcher.match_body(message_body_text(raw))
                if records:
                    self._remember(matched, records, folder, 'hidden Ref token')
            if self.progress:
                # Second phase of the same folder: the UI would otherwise sit
                # at 100 % for as long as the bodies take.
                self.progress(min(start + _BODY_BATCH, len(uids)), len(uids))
        return capped

    @staticmethod
    def _uid_int(uid: Optional[bytes]) -> int:
        """UID as an int; 0 when the server did not send a usable one."""
        if uid is None:
            return 0
        try:
            return int(uid)
        except (TypeError, ValueError):
            return 0

    @staticmethod
    def _remember(matched: dict, records: list[dict], folder: str, how: str) -> None:
        """Add newly answered *records* to the match set (log each one once)."""
        for rec in records:
            key = ReplyMatcher.record_key(rec)
            if key in matched:
                continue
            matched[key] = rec
            logger.info(
                f"Reply found in {folder} via {how}: {rec.get('recipient_email')} "
                f"(email_sent_id={rec.get('id')}"
                + (f", profile={rec['profile_name']}" if rec.get('profile_name') else "")
                + ")"
            )
