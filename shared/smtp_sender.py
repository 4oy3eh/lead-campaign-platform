#!/usr/bin/env python3
"""
Shared SMTP send helper — used by EmailWorker and FollowupSendWorker.

Supports:
  - SMTP + STARTTLS  (port 587, default)
  - SMTP_SSL         (port 465)

Raises smtplib exceptions on failure; caller is responsible for retry logic.
"""

import copy
from collections.abc import Sequence
import io
import smtplib
import ssl
import logging
import html as html_module
from email.charset import QP, Charset
from email.generator import BytesGenerator
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.policy import SMTPUTF8, Compat32
from email.utils import getaddresses
import re
from typing import Any

from shared.delivery_outcome import DeliveryUnknownError

logger = logging.getLogger(__name__)


# utf-8 with quoted-printable bodies. Python's stock utf-8 charset encodes
# message bodies as base64, which hides the text from every content scanner on
# the way (SpamAssassin scores it as MIME_BASE64_TEXT, "message text disguised
# using base64 encoding") and inflates the message by a third. German text is
# almost pure ASCII, so QP only touches the umlauts and leaves the body legible
# in the raw source.
_UTF8_QP = Charset('utf-8')
_UTF8_QP.body_encoding = QP


def text_part(text: str, subtype: str = 'plain') -> MIMEText:
    """Build a utf-8 MIMEText body part encoded as quoted-printable.

    Args:
        text: Body content.
        subtype: MIME subtype — ``'plain'`` or ``'html'``.

    Returns:
        A MIMEText part with ``Content-Transfer-Encoding: quoted-printable``.
    """
    # typeshed types _charset as str, but MIMEText accepts a Charset instance
    # (Python docs: "Changed in version 3.5: _charset also accepts Charset
    # instances"); the instance carries the quoted-printable body encoding.
    return MIMEText(text, subtype, _UTF8_QP)  # ty: ignore[invalid-argument-type]


_ADDRESS_SEPARATORS = re.compile(r'[,;\s]+')


def normalize_bcc(value) -> list:
    """Normalize a Silent BCC setting into a clean list of addresses.

    Accepts what users and old configs actually contain: a list, a
    comma-separated string, or an Outlook-style semicolon-separated string.
    Splitting on ``,`` alone leaves ``"a@x.de; b@x.de"`` as one token, which
    RFC 5322 parses as an address group and turns into a bogus empty
    ``RCPT TO:<>`` in the envelope — strict MTAs answer 501 to that.

    Args:
        value: List, string, None, or any other stored representation.

    Returns:
        Deduplicated addresses (order preserved, comparison case-insensitive).
        Tokens without an ``@`` are dropped.
    """
    if not value:
        return []

    raw_parts: list = []
    if isinstance(value, str):
        raw_parts = _ADDRESS_SEPARATORS.split(value)
    elif isinstance(value, (list, tuple, set)):
        for item in value:
            if isinstance(item, str):
                raw_parts.extend(_ADDRESS_SEPARATORS.split(item))
    else:
        logger.warning(f"Ignoring silent_bcc of unsupported type {type(value).__name__}")
        return []

    cleaned: list = []
    seen: set = set()
    for part in raw_parts:
        addr = part.strip().strip('<>').strip()
        if not addr:
            continue
        if '@' not in addr:
            logger.warning(f"⚠️ Silent BCC entry is not an email address, skipped: {addr!r}")
            continue
        if addr.lower() in seen:
            continue
        seen.add(addr.lower())
        cleaned.append(addr)
    return cleaned


# Silent BCC copies per run. Every copy spends a recipient of the shared SES
# quota and lands in the customer's mailbox, while a sample monitors a large run
# just as well. A small run is a test, and those keep a copy of every mail.
_BCC_EVERY_MAIL_UP_TO = 100
_BCC_ALWAYS_FIRST = 10
_BCC_COPIES_BY_RUN_SIZE = ((600, 100), (1000, 200), (1500, 300))
_BCC_COPIES_ABOVE = 500


def bcc_copy_target(total: int) -> int:
    """How many Silent BCC copies a run of *total* mails should send.

    Args:
        total: Mails in the run.

    Returns:
        The number of copies; *total* itself for a small run.
    """
    if total <= _BCC_EVERY_MAIL_UP_TO:
        return total
    for run_size, copies in _BCC_COPIES_BY_RUN_SIZE:
        if total <= run_size:
            return copies
    return _BCC_COPIES_ABOVE


def bcc_copy_due(position: int, total: int) -> bool:
    """Decide whether the mail at *position* carries a Silent BCC copy.

    The first mails always do, so the operator sees the run start, and the rest
    are spread evenly over the remainder. The step is fractional, and rounding
    it would give every mail a copy for runs just above a threshold, so a copy
    goes wherever the scaled position crosses a whole number.

    Args:
        position: 0-based index of the mail in its run.
        total: Mails in the run.

    Returns:
        True when this mail should carry the copy.
    """
    target = bcc_copy_target(total)
    if target >= total or position < _BCC_ALWAYS_FIRST:
        return True
    spread = target - _BCC_ALWAYS_FIRST
    remaining = total - _BCC_ALWAYS_FIRST
    offset = position - _BCC_ALWAYS_FIRST
    return offset * spread // remaining != (offset + 1) * spread // remaining


# Shared by every outgoing mail so the three send workers cannot drift apart.
_HTML_BODY_STYLE = 'font-family:Arial,sans-serif;font-size:14px;line-height:1.6;'


def escape_html(value) -> str:
    """Escape a data value for inclusion in an HTML email.

    Anything that reaches the HTML part from the database or from a settings
    field must go through this. Company names really do carry the characters
    that break markup — measured over 9507 scraped rows: 1.1% contain ``&``,
    and there are names with ``>`` and with quotation marks. Unescaped, a
    quote inside an attribute closes it and the rest of the value becomes
    markup; ``<`` swallows text up to the next ``>``.

    ``markdown_to_html`` already escapes the message body; this is for the
    values interpolated around it — test-mode notices, quote attributions,
    signature fields.

    Args:
        value: Any value; ``None`` becomes an empty string.

    Returns:
        The value with ``&``, ``<``, ``>``, ``"`` and ``'`` escaped, so it is
        safe both as element text and inside an attribute.
    """
    if value is None:
        return ""
    return html_module.escape(str(value), quote=True)


def html_document(inner_html: str) -> str:
    """Wrap rendered body HTML in the minimal document every mail shares.

    The charset is declared with the legacy ``http-equiv`` form rather than the
    HTML5 ``<meta charset>``: the MIME headers already say utf-8 and modern
    clients need neither, but Outlook versions before 2010 consult the document
    meta and mis-render umlauts when it is absent.

    Args:
        inner_html: Body content, already escaped and marked up.

    Returns:
        A complete ``<html>`` document.
    """
    return (
        '<html><head>'
        '<meta http-equiv="Content-Type" content="text/html; charset=UTF-8">'
        '</head>'
        f'<body style="{_HTML_BODY_STYLE}">{inner_html}</body></html>'
    )


def build_body_node(
    plain_text: str,
    html_text: str,
    inline_images: list | None = None,
) -> MIMEMultipart:
    """Build the body node holding the plain and HTML alternatives.

    Args:
        plain_text: ``text/plain`` alternative.
        html_text: ``text/html`` alternative.
        inline_images: Inline parts referenced by ``cid:`` from the HTML
            (signature images). When present the alternatives are wrapped in a
            ``multipart/related`` so the CIDs resolve.

    Returns:
        ``multipart/related`` when there are inline images, otherwise
        ``multipart/alternative``. The caller wraps it in ``multipart/mixed``
        only if it also has attachments.
    """
    alternative = MIMEMultipart('alternative')
    alternative.attach(text_part(plain_text, 'plain'))
    alternative.attach(text_part(html_text, 'html'))

    if not inline_images:
        return alternative

    # RFC 2387: multipart/related declares which part is the root.
    related = MIMEMultipart('related', type='multipart/alternative')
    related.attach(alternative)
    for image in inline_images:
        related.attach(image)
    return related


_RECIPIENT_HEADERS = ('To', 'Cc', 'Bcc')


class NoRecipientsError(smtplib.SMTPException):
    """No address in To/Cc/Bcc could be parsed into an envelope recipient.

    Raised instead of handing the server a transaction it can only reject:
    a permanent failure, since the same message would fail identically on the
    next attempt.
    """


def envelope_recipients(msg: MIMEMultipart) -> list:
    """Collect the deduplicated envelope recipients of *msg* from To/Cc/Bcc.

    ``send_message()`` derives the envelope itself when no ``to_addrs`` is
    given, and does it in two ways this function deliberately avoids.

    It keeps duplicates. smtplib records RCPT TO failures in a dict keyed by
    address and then decides "the server refused everyone" by comparing
    ``len(senderrs)`` with ``len(to_addrs)`` — so one address listed twice (a
    test-mode recipient that is also the Silent BCC) collapses to a single
    dict key, ``1 != 2``, and smtplib concludes somebody was accepted. It
    sends DATA into a transaction holding zero recipients, the server answers
    ``554 5.5.1 Error: no valid recipients``, and the real per-recipient
    rejection is discarded. That is a masked error, not a delivery problem:
    the campaign log showed the 554 while the reason the provider gave at
    RCPT TO — the only thing that says what to fix — was never written down.

    It also parses To, Cc and Bcc as one joined list, and ``getaddresses()``
    answers a *whole* malformed list with a single empty address (on CPython
    with the CVE-2023-27043 fix: 3.11.10+, 3.12.6+, 3.13), so one bad
    Silent BCC entry can erase the customer from the envelope. Parsing each
    header on its own keeps that damage local, and names the header at fault
    in the log.

    Args:
        msg: The assembled message; headers are read, never modified.

    Returns:
        Addresses in header order, first spelling kept, compared
        case-insensitively. Empty when nothing parsable is present.
    """
    return [
        address
        for addresses in envelope_by_header(msg).values()
        for address in addresses
    ]


def envelope_by_header(msg: MIMEMultipart) -> dict:
    """Split the envelope of *msg* into its To, Cc and Bcc parts.

    What :func:`envelope_recipients` returns as one list, kept apart by the
    header it came from — because an API that takes the envelope as a
    structure rather than as an SMTP conversation needs it that way (see
    ``shared.ses_sender``, where this becomes ``Destination``).

    Deduplication is shared across the three headers, exactly as in the
    flattened form: in test mode the recipient IS the Silent BCC, and listing
    that address under both To and Bcc would deliver — and bill — it twice.
    The first header it appears in keeps it.

    :func:`envelope_recipients` is defined as the flattening of this, so the
    two can never disagree about who is in the envelope.

    Args:
        msg: The assembled message; headers are read, never modified.

    Returns:
        ``{"To": [...], "Cc": [...], "Bcc": [...]}``, every key present, each
        list possibly empty.
    """
    seen: set = set()
    return {
        header: _addresses_in(msg, (header,), seen=seen)
        for header in _RECIPIENT_HEADERS
    }


def _addresses_in(msg: MIMEMultipart, headers: tuple, seen: set | None = None) -> list:
    """Parse *headers* of *msg* one at a time into a deduplicated address list.

    Args:
        msg: The assembled message; headers are read, never modified.
        headers: Header names, in the order they should appear.
        seen: Lower-cased addresses already claimed by an earlier call, which
            this one must skip and adds to. Pass one set across several calls
            to keep deduplication global; omit it to deduplicate only within
            *headers*.

    Returns:
        Addresses in header order, first spelling kept, compared
        case-insensitively.
    """
    recipients: list = []
    if seen is None:
        seen = set()
    for header in headers:
        for raw in msg.get_all(header) or []:
            parsed = [addr for _name, addr in getaddresses([str(raw)]) if addr]
            if not parsed:
                logger.warning(
                    f"⚠️ No usable address in the {header} header, "
                    f"nothing delivered to it: {str(raw)!r}"
                )
                continue
            for addr in parsed:
                if addr.lower() in seen:
                    logger.debug(f"Envelope: {addr} already listed, not sent twice")
                    continue
                seen.add(addr.lower())
                recipients.append(addr)
    return recipients


def intended_recipients(msg: MIMEMultipart) -> list:
    """Return the addresses the message is actually FOR - To and Cc.

    Bcc is deliberately excluded. It carries the monitoring copy the customer
    sends to their own mailbox on every campaign, which means the envelope
    almost always holds two addresses, and smtplib only raises when the server
    refuses ALL of them. A firm whose mailbox no longer exists was therefore
    refused at RCPT TO while the monitoring copy was accepted, and the send
    returned normally - the firm was recorded as contacted, queued for a
    follow-up two weeks later and then excluded from every later campaign as
    "already written to". See :func:`smtp_send`.

    Args:
        msg: The assembled message; headers are read, never modified.

    Returns:
        The To and Cc addresses, deduplicated, in header order.
    """
    return _addresses_in(msg, ('To', 'Cc'))


def flatten_for_wire(msg: MIMEMultipart) -> bytes:
    """Serialize *msg* the way an SMTP client actually puts it on the wire.

    ``msg.as_bytes()`` is NOT that, in two ways that both do real damage and
    neither of which announces itself:

    - It keeps the ``Bcc`` header. The Silent BCC carries the customer's own
      monitoring address, so handing those bytes to a transport verbatim
      prints it in every firm's copy. ``smtplib.send_message`` deletes the
      header itself, which is the only reason nobody has had to think about
      this before.
    - It separates lines with a bare LF where RFC 5322 requires CRLF. Measured
      on this app's own message shape: 0 CRLF pairs against 15 bare LFs. With
      bare LF the quoted-printable soft breaks that :data:`_UTF8_QP`
      deliberately produces are malformed, and DKIM body canonicalisation is
      undefined.

    The message is copied before the header is removed. A delivery attempt is
    retried with the same object (see ``EmailWorker._send_with_retries``), and
    sending must not mutate what it was handed. The copy is shallow, exactly
    as in ``smtplib``: ``del`` rebinds the header list on the copy and leaves
    the caller's intact.

    Args:
        msg: The assembled message.

    Returns:
        The message as bytes, Bcc removed, CRLF line endings.
    """
    out = copy.copy(msg)
    # Deleting an absent header is a no-op, and the match is case-insensitive,
    # so this also catches the ``msg['BCC']`` spelling the workers use.
    del out['Bcc']
    del out['Resent-Bcc']

    buffer = io.BytesIO()
    BytesGenerator(buffer, mangle_from_=False, policy=msg.policy).flatten(
        out, linesep='\r\n'
    )
    return buffer.getvalue()


def _connect_and_login(smtp_config: dict) -> smtplib.SMTP:
    """Open a TLS session to the configured server and authenticate.

    Port selection:
      465  → SMTP_SSL  (TLS from the start)
      587  → SMTP + STARTTLS  (upgrade to TLS mid-session)
      other → SMTP + STARTTLS  (same as 587; most servers accept it)

    Args:
        smtp_config: dict with keys smtp_host, smtp_port, smtp_user, smtp_password.

    Returns:
        A logged-in client. The caller owns it and must close it — using it as a
        context manager sends QUIT on the way out.

    Raises:
        ssl.SSLCertVerificationError: The server's certificate is not one the
            system trusts, or not for *host*. Nothing was sent, not even the login.
        smtplib.SMTPException or subclass on protocol or login failure.
        OSError on network failure.
    """
    host = smtp_config['smtp_host']
    port = int(smtp_config.get('smtp_port', 587))
    user = smtp_config['smtp_user']
    password = smtp_config['smtp_password']

    logger.info(f"SMTP connecting → {host}:{port} ({user})")

    # smtplib checks the certificate only with a context that does; without
    # one, anyone on the way could read the login and every mail.
    context = ssl.create_default_context()
    if port == 465:
        server = smtplib.SMTP_SSL(host, port, timeout=30, context=context)
    else:
        server = smtplib.SMTP(host, port, timeout=30)
        server.ehlo()
        server.starttls(context=context)
        server.ehlo()
    server.login(user, password)
    return server


class SenderRejectedError(smtplib.SMTPException):
    """The server will not accept mail from the configured sender address.

    Permanent by nature: it is an authorisation decision about the account, so
    the same message fails identically on every retry.
    """


def verify_sender(smtp_config: dict, probe_recipient: str | None = None) -> None:
    """Ask the server whether it will accept this sender, sending nothing.

    Runs one throwaway transaction — MAIL FROM, RCPT TO, RSET — and never
    reaches DATA, so no mail is delivered and nothing is queued.

    Testing the login alone is not enough, and neither is MAIL FROM. Postfix
    defers sender restrictions to the recipient stage by default
    (``smtpd_delay_reject = yes``), so a relay that will refuse the campaign's
    From-address still answers MAIL FROM with 250. That is exactly how a
    customer campaign came to fail on every one of six companies with
    ``553 5.7.1 <…>: Sender address rejected: not owned by user <login>``
    while the Settings dialog — which stopped at MAIL FROM — reported the
    sender as accepted. Only RCPT TO tells the truth.

    Args:
        smtp_config: Same dict :func:`smtp_send` takes.
        probe_recipient: Address to name in RCPT TO. Defaults to the
            authenticated mailbox: sender ownership is checked independently of
            the recipient, and the account's own address cannot be refused for
            being unknown or unroutable, so the probe cannot raise a false
            alarm about a recipient.

    Raises:
        SenderRejectedError: The server refused the sender (or the probe
            recipient); the message quotes its reply verbatim.
        smtplib.SMTPException or subclass, OSError: connection or login failure.
    """
    sender = smtp_config.get('from_email') or smtp_config['smtp_user']
    recipient = probe_recipient or smtp_config['smtp_user']

    with _connect_and_login(smtp_config) as server:
        code, reply = server.mail(sender)
        if code not in (250, 251):
            server.rset()
            raise SenderRejectedError(
                f"The server refused {sender} as sender at MAIL FROM: "
                f"{code} {reply.decode('utf-8', 'replace')}"
            )

        code, reply = server.rcpt(recipient)
        # Roll the transaction back either way: an accepted probe must not
        # leave a half-open transaction behind on the server.
        server.rset()
        if code not in (250, 251):
            raise SenderRejectedError(
                f"The server refused mail from {sender} (probed with recipient "
                f"{recipient}): {code} {reply.decode('utf-8', 'replace')}"
            )

    logger.info(f"✅ SMTP accepts {sender} as sender")


#: How smtplib says the server offers no STARTTLS or no AUTH. The same class
#: also refuses one non-ASCII address (SMTPUTF8): that one is about one firm.
_NOT_OFFERED = ("STARTTLS extension not supported by server",
                "SMTP AUTH extension not supported by server")


def security_not_offered(exc: BaseException) -> bool:
    """Does the server no longer offer STARTTLS or AUTH?

    Nothing was sent then, not even the login, and no firm can be mailed.

    Args:
        exc: A failure :func:`smtp_send` or :func:`verify_sender` raised.
    """
    return isinstance(exc, smtplib.SMTPNotSupportedError) and str(exc).startswith(_NOT_OFFERED)


#: The note a failure carries once the server had accepted the sender: it was
#: reached, so the failure is about this mail, not about the server.
SENDER_ACCEPTED = "The server had accepted the sender (MAIL FROM)."


def sender_was_accepted(exc: BaseException) -> bool:
    """Did *exc* come after the server had accepted the sender?

    Args:
        exc: A failure :func:`smtp_send` raised.
    """
    return SENDER_ACCEPTED in getattr(exc, "__notes__", ())


def _watch(server: smtplib.SMTP) -> tuple[list[int], list[int]]:
    """Record every reply code of *server*, and the reply codes to MAIL FROM.

    Args:
        server: A logged-in client.

    Returns:
        The two lists, filled as the transaction runs.
    """
    codes: list[int] = []
    sender_codes: list[int] = []
    read_reply, send_mail = server.getreply, server.mail

    def getreply() -> tuple[int, bytes]:
        reply = read_reply()
        codes.append(reply[0])
        return reply

    def mail(sender: str, options: Sequence[str] = ()) -> tuple[int, bytes]:
        reply = send_mail(sender, options)
        sender_codes.append(reply[0])
        return reply

    server.getreply, server.mail = getreply, mail
    return codes, sender_codes


class _Compat32WithSmtpUtf8(Compat32):
    """compat32 with the ``utf8`` switch ``smtplib`` flips for SMTPUTF8.

    Every message here is built with the stdlib MIME classes and so carries
    ``compat32``. Once an envelope address is not ASCII (``müller@…``,
    ``info@bäckerei.example``) and the server offers SMTPUTF8, ``smtplib``
    flattens with ``msg.policy.clone(utf8=True)``; compat32 has no ``utf8`` and
    raised ``TypeError``, so such a firm could never be mailed. Switched on,
    text headers are written the way :data:`email.policy.SMTPUTF8` writes them:
    the address as it is (RFC 6532), not as an encoded-word no client reads as
    an address. Switched off, which it is for every ASCII mail, this is plain
    compat32 and the mail is flattened exactly as before.
    """

    utf8 = False

    def fold_binary(self, name: str, value: Any) -> bytes:
        """Fold one header for the wire.

        Args:
            name: Header name.
            value: Header value as the message stores it.

        Returns:
            The folded header, UTF-8 under ``utf8``, otherwise as compat32 folds it.
        """
        if self.utf8 and isinstance(value, str):
            smtputf8 = SMTPUTF8.clone(
                linesep=self.linesep, max_line_length=self.max_line_length
            )
            return smtputf8.fold_binary(name, value)
        return super().fold_binary(name, value)


_COMPAT32_WITH_SMTPUTF8 = _Compat32WithSmtpUtf8()


def _smtputf8_ready(msg: MIMEMultipart) -> MIMEMultipart:
    """Return *msg* in a form ``smtplib`` can also send to a non-ASCII address.

    Only a compat32 message gets the policy that can (see
    :class:`_Compat32WithSmtpUtf8`); an ``EmailMessage`` can already. The copy
    is shallow, as in ``smtplib``: the caller's message is not changed.

    Args:
        msg: The assembled message.

    Returns:
        A copy carrying :data:`_COMPAT32_WITH_SMTPUTF8`, or *msg* itself.
    """
    if type(msg.policy) is not Compat32:
        return msg
    out = copy.copy(msg)
    out.policy = _COMPAT32_WITH_SMTPUTF8
    return out


def _hand_over(server: smtplib.SMTP, msg: MIMEMultipart, recipients: list[str]) -> dict:
    """Run one mail transaction and hang up.

    Not ``with server:``, which raises when QUIT goes wrong: an accepted mail
    would count as failed and be sent again, and a refusal would be hidden.

    Args:
        server: A logged-in client; closed afterwards.
        msg: The assembled message.
        recipients: The envelope.

    Returns:
        The refused recipients, as ``smtplib`` reports them.

    Raises:
        DeliveryUnknownError: The session broke after the server had asked for
            the text (354), so it may have the mail.
        smtplib.SMTPException or subclass, OSError: The mail was not taken;
            noted with :data:`SENDER_ACCEPTED` once MAIL FROM got a 250.
    """
    codes, sender_codes = _watch(server)
    try:
        return server.send_message(_smtputf8_ready(msg), to_addrs=recipients)
    except Exception as exc:
        refused = isinstance(exc, smtplib.SMTPDataError) and 400 <= exc.smtp_code < 600
        if 354 in codes and not refused:
            raise DeliveryUnknownError(repr(exc)) from exc
        if 250 in sender_codes:
            exc.add_note(SENDER_ACCEPTED)
        raise
    finally:
        try:
            server.quit()
        except (smtplib.SMTPException, OSError) as exc:
            logger.info(f"SMTP session did not end cleanly, the mail is not affected: {exc}")


def smtp_send(smtp_config: dict, msg: MIMEMultipart) -> None:
    """
    Connect, authenticate, and send *msg* via SMTP.

    Port selection:
      465  → SMTP_SSL  (TLS from the start)
      587  → SMTP + STARTTLS  (upgrade to TLS mid-session)
      other → SMTP + STARTTLS  (same as 587; most servers accept it)

    The envelope is built by :func:`envelope_recipients` and passed explicitly,
    rather than left to ``send_message()`` — see there for why a duplicated
    address otherwise turns a plain recipient rejection into an unexplained
    ``554 no valid recipients``.

    Recipients the server refuses are logged as a warning: smtplib returns them
    instead of raising as long as at least one recipient was accepted, so they
    would otherwise vanish silently. A refused *addressee* (To/Cc) is more than
    a warning, though - when every addressee is refused and only the Silent BCC
    copy got through, nothing reached the firm, and this raises
    ``SMTPRecipientsRefused`` so the caller records a failure instead of a send.

    Args:
        smtp_config: dict with keys smtp_host, smtp_port, smtp_user, smtp_password
        msg:         fully assembled MIME message (From/To/Subject already set)

    Raises:
        NoRecipientsError: the message carries no parsable recipient address.
        smtplib.SMTPRecipientsRefused: the server refused every addressee —
            carries the reply it gave for each one. Raised by smtplib when it
            refuses the whole envelope, and here when it refuses every To/Cc
            address while accepting a Silent BCC copy.
        DeliveryUnknownError: the connection broke while the text was on its
            way; the server may have the mail.
        smtplib.SMTPException or subclass on any other SMTP error
        OSError on network failure
    """
    recipients = envelope_recipients(msg)
    if not recipients:
        listed = ', '.join(
            f"{header}={msg[header]!r}"
            for header in _RECIPIENT_HEADERS
            if msg[header] is not None
        )
        raise NoRecipientsError(
            f"No usable recipient address in the message "
            f"({listed or 'To/Cc/Bcc all absent'})"
        )

    # The one line that says what actually went into RCPT TO. Without it a
    # refused recipient can only be guessed at from the server's reply.
    logger.info(f"SMTP envelope → {', '.join(recipients)}")

    refused = _hand_over(_connect_and_login(smtp_config), msg, recipients)

    if refused:
        details = ', '.join(f"{addr} ({code} {err})" for addr, (code, err) in refused.items())
        logger.warning(f"⚠️ SMTP refused {len(refused)} recipient(s): {details}")

        # smtplib raises only when the server refuses EVERY envelope address.
        # The Silent BCC copy to the customer's own mailbox is on for every
        # campaign, so the envelope practically always holds a second address
        # that is accepted - and a firm refused at RCPT TO came back as a
        # successful send. Judge the addressees on their own.
        intended = intended_recipients(msg)
        wanted = {addr.lower() for addr in intended}
        refused_intended = {
            addr: reply for addr, reply in refused.items() if addr.lower() in wanted
        }
        if intended and len(refused_intended) == len(intended):
            logger.error(
                f"❌ Every addressee refused, only copies were accepted: {details}"
            )
            raise smtplib.SMTPRecipientsRefused(refused_intended)

    logger.debug("SMTP send OK")


def markdown_to_text(text: str) -> str:
    """Strip the custom markup tags for the ``text/plain`` alternative.

    The HTML alternative goes through :func:`markdown_to_html`, which turns the
    tags into real markup; the plain alternative used to take the template
    output raw, so every tag the templates use went out to the recipient
    verbatim — "Mit freundlichen Grüßen{br}Mara Beispiel" was received exactly
    like that.

    Mirrors :func:`markdown_to_html` tag for tag:
      {right}…{/right} / {center}… / {left}… / {blue}… → the wrapped text
      {blank:X}                                        → removed (the template's
                                                         own newlines carry the gap)
      {br}                                             → newline
      **bold**                                         → bold

    Unknown ``{…}`` sequences are left untouched: an unresolved placeholder is
    a template bug and must stay visible rather than be silently eaten.
    """
    def _unwrap(tag: str, value: str) -> str:
        return re.sub(
            rf'\{{{tag}\}}(.*?)\{{/{tag}\}}',
            lambda m: m.group(1).strip(),
            value,
            flags=re.DOTALL,
        )

    for tag in ('right', 'center', 'left', 'blue'):
        text = _unwrap(tag, text)

    text = re.sub(r'\{blank:[\d.]+\}', '', text)
    text = text.replace('{br}', '\n')
    text = re.sub(r'\*\*(.+?)\*\*', r'\1', text)
    return text


def markdown_to_html(text: str) -> str:
    """
    Convert custom markdown tags to inline HTML.

    Supported:
      {right}…{/right}   → text-align: right
      {center}…{/center} → text-align: center
      {left}…{/left}     → text-align: left
      {blank:X}          → vertical spacer (X cm)
      {blue}…{/blue}     → color: blue
      {br}               → <br/>
      **bold**            → <strong>bold</strong>
      \\n\\n / \\n         → <br><br> / <br>

    The input is plain template text, so ``&``, ``<`` and ``>`` are escaped
    first. Without that a company name or an AI paragraph containing angle
    brackets ("Müller <Holding> GmbH") is parsed as an unknown tag and silently
    disappears from the rendered HTML while staying visible in the plain part.
    """
    # Escape before the markup below inserts real tags.
    text = html_module.escape(text, quote=False)

    def _block(tag: str, style: str, text: str) -> str:
        return re.sub(
            rf'\{{{tag}\}}(.*?)\{{/{tag}\}}',
            lambda m: f'<div style="{style}">{m.group(1).strip()}</div>',
            text,
            flags=re.DOTALL,
        )

    text = _block('right',  'text-align: right;',  text)
    text = _block('center', 'text-align: center;', text)
    text = _block('left',   'text-align: left;',   text)

    text = re.sub(
        r'\{blank:([\d.]+)\}',
        lambda m: f'<div style="height: {float(m.group(1)) * 37.8:.0f}px;"></div>',
        text,
    )

    text = re.sub(
        r'\{blue\}(.*?)\{/blue\}',
        lambda m: f'<span style="color: blue;">{m.group(1)}</span>',
        text,
        flags=re.DOTALL,
    )

    text = text.replace('{br}', '<br/>')
    text = re.sub(r'\*\*(.+?)\*\*', r'<strong>\1</strong>', text)
    text = text.replace('\n\n', '<br><br>').replace('\n', '<br>')

    return text
