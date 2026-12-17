"""Shared builders for threaded followup (email_2) messages.

Both followup senders must produce the *same* message: the email_2 body plus
a regenerated quote of the original email_1, and the two re-rendered PDF
letters. This module holds that shared logic so the manual sender
(:class:`workers.followup_worker.FollowupSendWorker`) and the scheduled/auto
sender (:class:`workers.followup_scheduled_worker.FollowupScheduledWorker`)
cannot drift apart — a past drift left auto followups without the email_1
quote and PDF attachments entirely.

All functions are pure: they take the company row and the resolved
smtp/settings/config explicitly rather than reading worker state.
"""

from __future__ import annotations

import logging
import os
import smtplib
import ssl
import time
from collections.abc import Callable
from datetime import datetime
from typing import Any

from shared import mail_sender
from shared.smtp_sender import (
    escape_html, markdown_to_html, markdown_to_text, security_not_offered,
)
from workers.ki_text import uses_ki_token
from workers.paragraph_check import refusal
from workers.pdf_generator import discard_generated_pdfs, generate_pdf_letters
from workers.template_engine import TemplateEngine
from workers.template_loader import TemplateLoader
from shared.campaign_settings import TERMINLINK
from shared.delivery_outcome import DeliveryUnknownError, NotTakenInARow, UnknownOutcomes
from shared.i18n import tr
from shared.i18n_keys import K
from shared.profile_files import ProfileFilesUnreadable, read_patiently
from shared.profile_manager import ProfileStore
from shared.ses_sender import SendingQuotaExhausted
from shared.signature_builder import SignatureBuilder
from workers.email_worker import fails_for_every_firm, is_transient_send_error

logger = logging.getLogger(__name__)


class TemplatesUnreadable(ProfileFilesUnreadable):
    """The run's profile has no usable templates, so it can send no mail at all."""


class NotTakenNow(Exception):
    """The server did not take this one follow-up in three attempts.

    Its text is the last attempt's error; the firm stays at sent_1.
    """


class NotDelivered(Exception):
    """The mail server took nothing: unreachable, refused the connection, busy.

    Its text is the reason the run stops for.
    """


#: Failures that are about the account or the profile, not about one firm: every
#: remaining firm would fail identically, so the run stops and they stay open.
#: An untrusted certificate ends the connection before anything is handed over.
STOP_THE_RUN = (
    smtplib.SMTPAuthenticationError, SendingQuotaExhausted, ProfileFilesUnreadable,
    ssl.SSLCertVerificationError, NotDelivered,
)


#: Seconds before follow-up delivery attempts 2 and 3, as for a campaign.
_RETRY_DELAYS = (30, 60)


def wait_unless_stopped(
    seconds: float, is_stopped: Callable[[], bool],
    is_paused: Callable[[], bool] = lambda: False,
) -> None:
    """Wait *seconds* and on while paused, or less when the run is stopped.

    Args:
        seconds: How long.
        is_stopped: Whether Stop was pressed or the follow-up brake switched on.
        is_paused: Whether Pause was pressed.
    """
    deadline = time.monotonic() + seconds
    while not is_stopped():
        remaining = deadline - time.monotonic()
        if remaining <= 0 and not is_paused():
            return
        time.sleep(min(0.2, remaining) if remaining > 0 else 0.2)


def deliver(
    smtp_config: dict, msg: Any, is_stopped: Callable[[], bool],
    is_paused: Callable[[], bool] = lambda: False,
) -> DeliveryUnknownError | None:
    """Hand one follow-up to the mail server, trying again while nothing went out.

    Args:
        smtp_config: The run's sending settings.
        msg: The composed follow-up.
        is_stopped: Whether Stop was pressed or the follow-up brake switched on.
        is_paused: Whether Pause was pressed: the next attempt waits for Resume.

    Returns:
        None when it went out; the error when it may or may not have arrived.

    Raises:
        NotDelivered: The last of three attempts failed in a way that is not
            about this firm (see ``fails_for_every_firm``).
        Exception: Any other failure, as :func:`shared.mail_sender.send_with_backoff`;
            also the last one when Stop ended the attempts or the server would
            not take this one follow-up: the firm stays at sent_1.
    """
    for wait in (*_RETRY_DELAYS, None):
        try:
            mail_sender.send_with_backoff(smtp_config, msg, is_stopped=is_stopped)
            return None
        except DeliveryUnknownError as exc:
            return exc  # recorded like a sent one, so it is not sent again
        except Exception as exc:
            if isinstance(exc, STOP_THE_RUN) or not is_transient_send_error(exc):
                raise
            if is_stopped():  # Stop ended a wait inside the attempt
                raise
            if wait is None:
                if fails_for_every_firm(exc):
                    raise NotDelivered(tr(K.followup.not_delivered, detail=exc)) from exc
                logger.warning(f"⏭️ Follow-up to {msg['To']} not taken in three attempts, "
                               f"it stays at sent_1: {exc!r}")
                raise NotTakenNow(str(exc)) from exc
            logger.warning(f"Follow-up to {msg['To']} failed: {exc!r} — retrying in {wait}s")
            del msg["BCC"]  # the Silent BCC copy may have gone with this attempt: one per firm
            wait_unless_stopped(wait, is_stopped, is_paused=is_paused)
            if is_stopped():
                raise
    return None  # not reached: the last attempt always returns or raises


def why_the_run_stopped(exc: BaseException) -> str:
    """The reason a follow-up run gives for one of :data:`STOP_THE_RUN`.

    Args:
        exc: The failure that stopped it.

    Returns:
        The text the user reads after "Details".
    """
    if isinstance(exc, ssl.SSLCertVerificationError):
        return tr(K.followup.untrusted_certificate, detail=exc)
    if security_not_offered(exc):
        return tr(K.followup.no_tls_or_auth, detail=exc)
    return str(exc)


def send_counted(
    send: Callable[[], None], is_stopped: Callable[[], bool],
    unknown: UnknownOutcomes, not_taken: NotTakenInARow, last: bool,
) -> tuple[str, str]:
    """Send one follow-up and tell the run what came of it.

    One rule for both follow-up senders, so they cannot drift apart.

    Args:
        send: Builds and sends the firm's follow-up.
        is_stopped: Whether Stop was pressed.
        unknown: The unknown outcomes in a row so far.
        not_taken: The follow-ups in a row the server did not take for now.
        last: Whether no firm comes after this one.

    Returns:
        The outcome and a text: ``"sent"``; ``"failed"`` with the error;
        ``"stopped"`` when Stop ended a wait before anything went out;
        ``"stop"`` when no firm can be mailed, this one included, and
        ``"outage"`` when the last ones in a row may or may not have arrived
        or were not taken for now, both with the reason the run stops for. In all but ``"sent"`` and
        ``"failed"`` the firm stays at sent_1.
    """
    try:
        send()
    except Exception as exc:
        if is_stopped() and not isinstance(exc, DeliveryUnknownError):
            return "stopped", str(exc)
        # Not about this firm: an unreadable profile, rejected credentials, a
        # suspended account, an exhausted 24-hour quota, an untrusted
        # certificate. Every remaining firm would fail identically and the
        # follow-up senders have no retries, so carrying on turns one problem
        # into a run of silent losses.
        if isinstance(exc, STOP_THE_RUN) or security_not_offered(exc):
            return "stop", why_the_run_stopped(exc)
        # The mail server or SES is not answering.
        if unknown.note(False, str(exc)) and not last:
            return "outage", tr(K.followup.unknown_outcomes, count=unknown.in_a_row)
        # The server throttles: every further firm would wait 90 s for nothing.
        if not_taken.note(False, isinstance(exc, NotTakenNow)) and not last:
            return "outage", tr(K.followup.not_taken_in_a_row, count=not_taken.in_a_row)
        return "failed", str(exc)
    unknown.note(True, None)
    not_taken.note(True, False)
    return "sent", ""


def sending_allowed(config: Any) -> bool:
    """Is follow-up sending switched on? Asked live before every mail.

    Args:
        config: The app's ConfigManager.

    Returns:
        False while the app-wide follow-up brake is on.
    """
    return config.settings.followup.sending_enabled


def make_loader(profile_name: str, profile_id: str | None) -> TemplateLoader:
    """The templates of the run's profile, read again for every mail.

    Args:
        profile_name: The profile the run belongs to.
        profile_id: Its UUID when the run started, because the name can be given
            to another profile meanwhile. None when profile.json holds no id.

    Returns:
        A loader whose active set is this profile.

    Raises:
        TemplatesUnreadable: The profile cannot be loaded, or no name is given.
            The run stops: there is no other profile whose text would do.
    """
    loader = TemplateLoader()
    if (profile_name in loader.template_sets
            and ProfileStore(loader.templates_dir).is_profile(profile_name, profile_id)):
        loader.set_active_set(profile_name)
        return loader
    raise TemplatesUnreadable(
        f"profile '{profile_name}' cannot be loaded: it was renamed or deleted, "
        "or one of its files is damaged"
    )


def read_profile_files(
    profile_name: str, profile_data: dict, is_stopped: Callable[[], bool]
) -> tuple[TemplateLoader, str, list, str]:
    """Templates and signature for one mail, waiting for files in use.

    Args:
        profile_name: The profile the run belongs to.
        profile_data: Its profile.json, read when the run started.
        is_stopped: True once the run was stopped.

    Returns:
        ``(loader, signature_html, signature_images, signature_text)``.

    Raises:
        ProfileFilesUnreadable: A file stayed unreadable. The run stops.
    """
    def read() -> tuple[TemplateLoader, str, list, str]:
        loader = make_loader(profile_name, profile_data.get("id"))
        signature = SignatureBuilder(profile_name)
        html, images = signature.build(profile_data)
        return loader, html, images, signature.build_text(profile_data)

    return read_patiently(read, is_stopped)


def _resolve_terminlink(settings: dict, config: Any) -> str:
    """Return the booking link for this follow-up.

    The campaign's own answer, by KEY PRESENCE - an empty link is a legitimate
    choice, and on an ``or`` fallback it reached the ACTIVE profile's link and
    put one firm's booking page into another firm's letter.

    Only when the campaign carries no answer at all does this consult the app
    layer, and it has to ask for that explicitly: the registry leaves
    ``TERMINLINK.config_path`` unset precisely so no code reaches the active
    profile's link by accident. The manual follow-up tab runs the active
    profile, so there the app value IS this firm's value; a scheduled
    follow-up always carries its own key and never gets here.

    Args:
        settings: The campaign's frozen settings for this firm.
        config: The app's ConfigManager, consulted only when the campaign is silent.

    Returns:
        The booking link, possibly an empty string.
    """
    if TERMINLINK.layer_of(run=settings) != "default":
        return TERMINLINK.resolve(run=settings)
    return config.settings.campaign.terminlink


def pdf_context(company_data: dict) -> dict:
    """Return pdf_count/has_pdf_* template variables from a stored followup row.

    ``pdf_count`` is what the original campaign email attached (0/1/2); the
    followup reproduces exactly the same set. Missing/invalid values fall back
    to 2 (the historical always-two-PDFs behavior).
    """
    try:
        pdf_count = int(company_data.get("pdf_count", 2))
    except (TypeError, ValueError):
        pdf_count = 2
    pdf_count = max(0, min(2, pdf_count))
    return {
        "pdf_count": pdf_count,
        "has_pdf_1": pdf_count >= 1,
        "has_pdf_2": pdf_count >= 2,
    }


def stored_paragraph(company_data: dict) -> str:
    """The AI paragraph stored with the first mail, or "" when the content check refuses it.

    A row may hold a paragraph written before the check existed; a refused
    one is treated exactly like one that was never stored.

    Args:
        company_data: Followup row (``ki_text``, ``website``).
    """
    text = str(company_data.get("ki_text") or "")
    if text.strip() and refusal(text, [company_data.get("website") or ""]) is None:
        return text
    return ""


def should_reproduce_email1(company_data: dict, loader: TemplateLoader) -> bool:
    """Decide whether the followup should rebuild the original email_1.

    Mirrors how email_1 itself treats AI text: a template counts as AI-driven
    when it contains the ``{ki_url_text}`` placeholder (same rule as
    ``EmailWorker._load_ai_templates``). From that:

    - email_1 template has **no** ``{ki_url_text}``: email_1 was fully static, so
      it can always be reproduced as the plain original (no AI paragraph).
    - email_1 template **uses** ``{ki_url_text}``: reproduce only when the AI text
      was actually stored (``ki_text``) and passes the content check
      (:func:`stored_paragraph`). If it is missing or refused we do **not**
      fabricate a different "original" — the quote is skipped entirely.

    Args:
        company_data: Followup row (provides ``ki_text``).
        loader:       Templates of the run's profile (:func:`make_loader`).

    Returns:
        True if the email_1 quote (and its PDFs) should be built.
    """
    stored = str(company_data.get("ki_text") or "").strip()
    has_ki = bool(stored_paragraph(company_data))
    if stored and not has_ki:
        refused = refusal(stored, [company_data.get("website") or ""])
        logger.warning(f"⚠️ {company_data.get('firma', '?')}: stored AI text refused "
                       f"({refused.value if refused else '?'}), quoted as none")
    template = loader.get_template("email_1")
    if not template:
        return has_ki
    if not uses_ki_token(template):
        return True
    return has_ki


def render_email1_body(
    company_data: dict, settings: dict, config: Any, loader: TemplateLoader
) -> str:
    """Re-render the original email_1 body from stored company data."""
    ctx = {
        "anrede_line": company_data.get("anrede_line", ""),
        "anrede_short": company_data.get("anrede_short", ""),
        "datum_schreiben_1": company_data.get("letter_date_1", ""),
        "datum_schreiben_2": company_data.get("letter_date_2", ""),
        "ki_url_text": stored_paragraph(company_data),
        "terminlink": _resolve_terminlink(settings, config),
        **pdf_context(company_data),
    }
    return TemplateEngine().render(loader.get_template("email_1"), ctx)


def format_sent_at(sent_at: Any) -> tuple[str, str]:
    """Return (date_str, time_str) from a sent_at value (datetime or string)."""
    if sent_at and hasattr(sent_at, "strftime"):
        return sent_at.strftime("%d.%m.%Y"), sent_at.strftime("%H:%M")
    return (str(sent_at)[:10] if sent_at else ""), ""


def build_quote_html(
    company_data: dict,
    sent_at: Any,
    smtp_config: dict,
    settings: dict,
    config: Any,
    loader: TemplateLoader,
    sig_html: str = "",
) -> str:
    """Reconstruct email_1 and wrap it in a Gmail-style HTML blockquote.

    *sig_html* is the same signature used in email_2 itself, appended inside the
    blockquote after the body so the quoted email_1 matches what the recipient
    originally received.
    """
    body = render_email1_body(company_data, settings, config, loader)
    html = markdown_to_html(body)

    date_str, time_str = format_sent_at(sent_at)
    sender_name = smtp_config.get("from_name", "")
    sender_email = smtp_config.get("from_email", "")
    # The angle brackets are literal markup; the values around them are data.
    attribution = (
        f"Am {escape_html(date_str)} um {escape_html(time_str)} schrieb "
        f"{escape_html(sender_name)} &lt;{escape_html(sender_email)}&gt;:"
    )

    return (
        "<br>"
        f'<div style="font-size:12.8px;color:#222;">{attribution}</div>'
        '<blockquote style="margin:0 0 0 0.8ex;border-left:1px solid '
        'rgb(204,204,204);padding-left:1ex;">'
        f'<div style="font-family:Arial,sans-serif;font-size:14px;'
        f'line-height:1.6;">{html}</div>'
        f"{sig_html}"
        "</blockquote>"
    )


def build_quote_plain(
    company_data: dict,
    sent_at: Any,
    smtp_config: dict,
    settings: dict,
    config: Any,
    loader: TemplateLoader,
) -> str:
    """Build the plain-text RFC 3676 quoted original email_1."""
    body = markdown_to_text(
        render_email1_body(company_data, settings, config, loader)
    )

    date_str, time_str = format_sent_at(sent_at)
    sender_name = smtp_config.get("from_name", "")
    sender_email = smtp_config.get("from_email", "")
    attribution = (
        f"Am {date_str} um {time_str} schrieb "
        f"{sender_name} <{sender_email}>:"
    )

    quoted = "\n".join(
        f"> {line}" if line.strip() else ">" for line in body.splitlines()
    )
    return f"\n\n{attribution}\n{quoted}"


def generate_followup_pdfs(
    company_data: dict,
    pdf_dir: str,
    settings: dict,
    config: Any,
    loader: TemplateLoader,
) -> list[str]:
    """Re-generate the PDF letters that were originally attached, from stored data.

    Honors the stored ``pdf_count`` (0/1/2): returns an empty list for "no PDF",
    only letter_1 for 1, or both for 2 — matching the initial campaign email.
    """
    pdf_ctx = pdf_context(company_data)
    pdf_count = pdf_ctx["pdf_count"]
    if pdf_count <= 0:
        return []

    engine = TemplateEngine()
    terminlink = _resolve_terminlink(settings, config)

    ki_text = stored_paragraph(company_data)
    datum_1_str = company_data.get("letter_date_1", "")
    datum_2_str = company_data.get("letter_date_2", "")

    try:
        datum_1 = datetime.strptime(datum_1_str, "%d.%m.%Y")
    except (ValueError, TypeError):
        datum_1 = datum_1_str or datetime.now()

    try:
        datum_2 = datetime.strptime(datum_2_str, "%d.%m.%Y")
    except (ValueError, TypeError):
        datum_2 = datum_2_str or datetime.now()

    ctx = {
        "ki_url_text": ki_text,
        "anrede_line": company_data.get("anrede_line", ""),
        "datum_schreiben_1": datum_1,
        "datum_schreiben_2": datum_2,
        "terminlink": terminlink,
        **pdf_ctx,
    }

    letter_1 = engine.render_template("letter_1", loader.get_template("letter_1"), ctx)
    letter_2 = engine.render_template("letter_2", loader.get_template("letter_2"), ctx)

    message_data = {
        "firma": company_data.get("firma", company_data.get("company_name", "")),
        "ceo_gender": company_data.get("ceo_gender", ""),
        "ceo_name": company_data.get("ceo_name", ""),
        "strasse": company_data.get("strasse", ""),
        "plz": company_data.get("plz", ""),
        "ort": company_data.get("ort", company_data.get("city", "")),
        "datum_schreiben_1": datum_1,
        "datum_schreiben_2": datum_2,
        "letter_1_body": letter_1,
        "letter_2_body": letter_2,
    }

    os.makedirs(pdf_dir, exist_ok=True)
    pdf1_path, pdf2_path = generate_pdf_letters(
        message_data, pdf_dir, profile_name=loader.active_set, app_config=config
    )
    # Attach only as many letters as the original email did (letter_1 first).
    # Both were generated regardless, so the one not attached goes here.
    if pdf_count == 1:
        discard_generated_pdfs([pdf2_path])
        return [pdf1_path]
    return [pdf1_path, pdf2_path]
