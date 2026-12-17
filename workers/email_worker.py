#!/usr/bin/env python3
"""
Background email worker with SMTP sending and AI personalization.
"""

from PyQt6.QtCore import QThread, pyqtSignal
from email.mime.multipart import MIMEMultipart
from email.mime.application import MIMEApplication
from email.mime.base import MIMEBase
from email import encoders
import email.utils
import mimetypes
import smtplib
import ssl
import threading
import time
import logging
from dataclasses import dataclass
from datetime import date, datetime
from typing import Callable, List, Dict, Optional, TypeGuard
import os
import random
from shared.paths import get_app_data_dir
from shared.profile_manager import ProfileManager, ProfileStore
from shared.lead_mode import DEFAULT_LEAD_MODE, allows_contact_forms, allows_ki_text
from shared.person_name import gendered_salutation, is_usable_person_name
from shared import mail_domain, mail_sender
from shared.email_leads import first_address
from shared.ki_text_failures import (
    KI_TEXT_DAYS,
    AIFailuresInARow,
    TextRefusedError,
    ai_failure_reason,
    berlin_today,
    is_content_failure,
    ki_text_reason,
)
from shared.delivery_outcome import (
    DeliveryUnknownError, NotTakenInARow, UnknownOutcomes, may_have_arrived, shown_error,
)
from shared.i18n import tr
from shared.i18n_keys import K
from shared.llm.client import make_llm
from shared.llm import pii
from shared.llm.errors import RATE_KINDS, AllEntriesOut, ErrorKind, LLMError
from shared.llm.gate import Gate
from shared.llm.retry import LLMEvent
from shared.ses_sender import SendingQuotaExhausted
from shared.smtp_sender import (
    NoRecipientsError,
    SenderRejectedError,
    bcc_copy_due,
    build_body_node,
    escape_html,
    html_document,
    markdown_to_html,
    markdown_to_text,
    normalize_bcc,
    security_not_offered,
    sender_was_accepted,
)
from workers.contact_form_engine import STOPPED, ContactFormEngine
from workers.letter_diagnostics import LetterDefect, new_report
from workers.ki_text import ki_language, uses_ki_token
from shared.profile_files import read_patiently
from shared.signature_builder import SignatureBuilder, SignatureUnreadable
from workers.template_engine import TemplateEngine
from workers.template_loader import TemplateLoader
from workers.pdf_generator import discard_generated_pdfs, generate_pdf_letters
from workers.reply_scanner import MAIL_ID_HEADER, hidden_ref_html
from workers.llm_status import event_text, provider_name
from workers.worker_base import WorkerBase

logger = logging.getLogger(__name__)

try:
    from workers.gemini_service import GeminiService
    GEMINI_AVAILABLE = True
except ImportError:
    GEMINI_AVAILABLE = False
    logger.warning("⚠️ Gemini modules not found - AI personalization disabled")


# Seconds to wait before delivery attempts 2 and 3.
_SMTP_RETRY_DELAYS = (30, 60)

# Failures that are about the ACCOUNT rather than this one mail, so every
# remaining company would fail identically. The campaign pauses instead of
# spending 90s of retries per firm and recording hundreds of failures the user
# then has to undo. Nothing went out: the firm is mailed once the run resumes.
# An untrusted certificate ends the connection before anything is handed over.
_PAUSE_CAMPAIGN = (
    smtplib.SMTPAuthenticationError, SendingQuotaExhausted, ssl.SSLCertVerificationError,
)

# Contact forms submitted at once. Each holds a database connection and a
# page fetch of up to 30 s, so at a low delay they outrun the mail loop and
# would pile up until PostgreSQL runs out of connections.
_MAX_FORM_THREADS = 5

# The text ``TemplateLoader`` seeds a new profile's templates with. It is a
# prompt for the operator, never content: if it survives into a body, the
# profile's templates were never filled in and the mail must not go out.
_TEMPLATE_SEED_TEXT = '[New template - add content here]'


@dataclass
class OutgoingEmail:
    """A composed message plus what recording it afterwards needs.

    Built once per company by :meth:`EmailWorker.compose_email` and reused
    across delivery retries, so a retry re-sends the identical message
    (same Message-ID) instead of regenerating PDFs and AI text.
    """

    msg: MIMEMultipart
    recipient_email: str
    recipient_name: str
    pdf_count: int
    letter1_str: str
    letter2_str: str
    #: The id the transport assigned, filled in after a successful send.
    #: Amazon SES replaces the Message-ID header with its own value and keys
    #: every bounce and complaint event on this instead; on SMTP it stays None
    #: because there our own Message-ID is what reached the recipient.
    provider_message_id: Optional[str] = None


#: The error text of a firm whose mail the server would not take now, for a
#: reason of its own: no failed row, it stays sendable, the run goes on.
LEFT_SENDABLE = "[left sendable]"


def fails_for_every_firm(exc: BaseException) -> bool:
    """True when the failure is not about this firm's mail.

    Connect, TLS, EHLO, login, SES or its proxy not reached, or the sender
    turned away for now (a 4xx at MAIL FROM: a rate limit, a server-wide
    problem): every firm after this one would fail the same way. A 4xx at
    RCPT or DATA, or an error nobody recognises, is about this one mail.

    Args:
        exc: A delivery failure ``is_transient_send_error`` accepted.
    """
    # Once the server took the sender, it was reached: a line it drops at this
    # firm's RCPT TO says nothing about the next firm.
    if sender_was_accepted(exc):
        return False
    if isinstance(exc, (smtplib.SMTPConnectError, smtplib.SMTPHeloError,
                        smtplib.SMTPServerDisconnected, smtplib.SMTPSenderRefused)):
        return True
    # Plain SMTPException: login() finds no AUTH method this client speaks ("No
    # suitable authentication method found"). STARTTLS or AUTH not offered at all
    # raise SMTPNotSupportedError, which is_transient_send_error calls permanent.
    if type(exc) is smtplib.SMTPException:
        return True
    # Socket and TLS errors; smtplib's own errors share the base class.
    return isinstance(exc, OSError) and not isinstance(exc, smtplib.SMTPException)


def is_transient_send_error(exc: BaseException) -> bool:
    """True when handing the same message to the server again could work.

    Consulted only for delivery failures. Type alone cannot decide this:
    ``smtplib.SMTPException`` and the socket errors of a dropped connection
    are both ``OSError`` subclasses, as are the local file errors PDF
    generation raises — which is why composition and delivery are separated
    into different phases rather than sharing one exception filter.

    Args:
        exc: The exception raised by the delivery attempt.

    Returns:
        False for permanent rejections (5xx, also for a refused recipient or
        sender), True for connection faults, 4xx and anything unrecognised.
    """
    if isinstance(exc, smtplib.SMTPRecipientsRefused):
        # Greylisting answers 450 at RCPT TO: "try again later".
        codes = [code for code, _text in exc.recipients.values()]
        return bool(codes) and all(400 <= code < 500 for code in codes)
    permanent = (
        smtplib.SMTPNotSupportedError,
        NoRecipientsError,
        SenderRejectedError,
        # An exhausted 24-hour SES quota cannot clear during a run, so it is
        # permanent here even though it is not a rejection. Without this it
        # would fall through to the "unknown means transient" default below
        # and spend 90s per firm on attempts that cannot succeed - and the
        # preflight would read it as "could not complete" and start anyway.
        SendingQuotaExhausted,
        DeliveryUnknownError,  # it may have arrived
    )
    if isinstance(exc, permanent):
        return False
    transient = (
        smtplib.SMTPServerDisconnected,
        smtplib.SMTPConnectError,
        smtplib.SMTPHeloError,
    )
    if isinstance(exc, transient):
        return True
    if isinstance(exc, smtplib.SMTPResponseException):
        return 400 <= exc.smtp_code < 500
    # OSError here is a socket-level fault: the file errors that share the
    # base class are raised during composition, never on this path.
    return True


class EmailWorker(QThread):
    """Background worker that sends personalized emails with AI text and PDF attachments."""

    #: The firm whose letter text is being generated, for the status line.
    _ki_company = ""

    # Signals
    progress = pyqtSignal(int, int)       # (current, total)
    email_sent = pyqtSignal(dict)          # company data
    email_failed = pyqtSignal(dict, str)   # company data, error
    status_changed = pyqtSignal(str)       # status message
    # Named ``finished_stats`` (not ``finished``) so the built-in
    # ``QThread.finished`` stays available for safe disposal.
    finished_stats = pyqtSignal(dict)      # final stats
    # Campaign-manager signals
    delay_started = pyqtSignal(int)        # seconds until next email
    rate_limit_started = pyqtSignal(int)   # seconds of 429 wait
    rate_limit_ended = pyqtSignal()        # 429 wait over
    # Contact-form parallel signals (emitted when send_forms=True)
    form_sent = pyqtSignal(dict)           # company dict — form submitted ok
    form_skipped = pyqtSignal(dict, str)   # company dict, reason — no form / captcha
    form_failed = pyqtSignal(dict, str)    # company dict, error message
    form_stats_update = pyqtSignal(int, int, int)  # (sent, skipped, failed) running totals
    
    def __init__(
        self,
        companies: List[Dict],
        config,
        gemini_config: Dict,
        smtp_config: Dict,
        campaign_settings: Dict,
        campaign_dates: Dict,
        db_manager,
        pdf_dir: str,
        test_mode: bool,
        test_email: str,
        profile_name: Optional[str] = None,
        pdf_profile_name: Optional[str] = None,
        llm=None,
        send_forms: bool = False,
        lead_mode: str = DEFAULT_LEAD_MODE,
        forms_analyzer=None,
        forms_sender: Optional[Dict] = None,
        forms_terminlink: str = "",
        forms_timeout: int = 30,
        forms_subject: str = "Anfrage / Kontakt",
        forms_templates: Optional[Dict] = None,
        snapshot_dir: Optional[str] = None,
        static_attachments: Optional[List[str]] = None,
        today: Optional[Callable[[], date]] = None,
    ):
        super().__init__()

        # The day a failed letter text is counted on (three-days rule);
        # German calendar days unless a test passes its own clock.
        self._today = today or berlin_today

        # Path to frozen binary assets for scheduled campaigns; None for immediate runs.
        self.snapshot_dir = snapshot_dir

        self.companies = companies
        self.config = config  # the app's ConfigManager
        self.smtp_config = smtp_config
        logger.debug(f"EmailWorker smtp_config keys: {list(smtp_config.keys())}")
        self.settings = campaign_settings
        self.campaign_dates = campaign_dates
        self.db = db_manager          # swapped for a dedicated connection in run()
        self._shared_db = db_manager  # backend reference for opening per-thread connections
        self.pdf_dir = pdf_dir
        # Absolute paths of static per-firm files attached to every email_1.
        self.static_attachments = static_attachments or []
        self.profile_name = profile_name
        # Human-readable profile name used to resolve the correct blank PDFs and
        # margin values for this campaign, independent of the currently active profile.
        self.pdf_profile_name = pdf_profile_name

        self.test_mode = test_mode
        self.test_email = test_email

        # Lead mode of the firm this run belongs to, frozen by
        # CampaignRunConfig. Decides whether KI-Text is generated at all.
        self.lead_mode = lead_mode

        # Parallel contact-form sending during email delay. A firm that does
        # not work with websites has no form to submit, and in Test Mode a
        # form would still reach the firm itself, whatever the caller passed —
        # CampaignRunConfig already forces both, and so does the UI.
        self.send_forms = send_forms and allows_contact_forms(lead_mode) and not test_mode
        if send_forms and test_mode:
            logger.info("🧪 TEST MODE: contact forms are off for this run")
        self._forms_analyzer = forms_analyzer
        if forms_analyzer is not None:  # the LLM client's waits end on this run's Stop
            forms_analyzer.gate = Gate(lambda: self._stop_requested)
        # contact_max/long/medium/short template strings injected into each company dict
        self._forms_templates = forms_templates or {}
        # running totals for form stats, updated from sub-threads
        self._form_sent = 0
        self._form_skipped = 0
        self._form_failed = 0
        self._form_stats_lock = threading.Lock()
        # tracks sub-threads so we can join them on stop
        self._form_threads: list[threading.Thread] = []
        self._form_slots = threading.BoundedSemaphore(_MAX_FORM_THREADS)
        # Frozen form-submission config. Each daemon builds its OWN engine bound
        # to a per-thread DB connection (_build_form_engine) — a shared engine
        # would force all daemons through one connection, which is not safe
        # across threads. self._form_engine here is just the send_forms flag /
        # availability sentinel; it is never used for DB writes.
        self._forms_sender = forms_sender or {}
        self._forms_subject = forms_subject
        self._forms_timeout = forms_timeout
        self._forms_terminlink = forms_terminlink
        self._form_engine: ContactFormEngine | None = (
            self._build_form_engine(db_manager) if self.send_forms else None
        )

        self._running = False
        self._stop_requested = False  # unlike _running, still False after a full run
        self._paused = False
        self._resume_event = threading.Event()
        self._resume_event.set()  # initially running (not paused)
        # A form thread pauses the run only when it is not paused yet.
        self._pause_lock = threading.Lock()
        self._rate_limited = False  # tracks active 429 state for rate_limit_ended signal

        # Stats — protected by _stats_lock for cross-thread reads from the controller
        self.sent_count = 0
        self.failed_count = 0
        self.left_count = 0  # left sendable: reserved until Reschedule
        self.ai_left_count = 0  # no AI text today: reserved, tried on another day
        self._stats_lock = threading.Lock()
        self.start_time = None
        # Why run() ended before its last firm, when the profile was the reason.
        self.stopped_because = ''

        self.ensure_files()

        self.ai_enabled = GEMINI_AVAILABLE
        self.gemini_service = None
        self.gemini_stats = {'generated': 0, 'failed': 0, 'skipped': 0}
        self._llm = llm

        if self.ai_enabled:
            try:
                # The process-wide LLM client (from the orchestrator): every
                # run shares the entries' cooldowns and daily quotas.
                self.gemini_service = GeminiService({'gemini': gemini_config}, llm=llm)
            except Exception as e:
                logger.error(f"❌ Gemini init failed: {e}", exc_info=True)
                self.ai_enabled = False

        # Templates that use {ki_url_text} — loaded once, reused per email
        self._ai_templates: Optional[Dict[str, str]] = None
        # Target language for the AI paragraph, parsed from {ki_url_text:LANG} in
        # the email_1 template. None = default German. Resolved with _ai_templates.
        self._ki_language: Optional[str] = None

        # Profile data for signature rendering — loaded once at construction time.
        # Uses pdf_profile_name (human-readable dir name) NOT profile_name (UUID).
        self._profile_data: Dict = self._load_profile_data()
    
    def ensure_files(self):
        """Create data/ and logs/ directories if missing."""
        _base = get_app_data_dir()
        os.makedirs(_base / "data", exist_ok=True)
        os.makedirs(_base / "logs", exist_ok=True)
    
    def _load_profile_data(self) -> Dict:
        """Load profile data for signature rendering.

        Uses ``pdf_profile_name`` (the human-readable directory name like "default")
        not ``profile_name`` which is the UUID used for DB table routing.

        Raises:
            ProfileUnreadable: The worker must not be created: its mails would go
                out without the sender's signature.
        """
        # pdf_profile_name is the human-readable name that maps to the directory.
        # profile_name is the UUID — it has no matching directory.
        name = self.pdf_profile_name or self.profile_name or 'default'
        logger.debug(
            f"Loading profile data for signature: name={name!r} "
            f"(pdf_profile_name={self.pdf_profile_name!r}, profile_name={self.profile_name!r})"
        )
        return ProfileManager(self.config, TemplateLoader()).load_profile_for_sending(name)

    def _save_failed(self, company: Dict, error_message: str) -> bool:
        """Mark company as failed in DB and emit signal. Helper to avoid duplication.

        Returns:
            True when the failed row was written; False when the write failed
            (logged, or journalled for a mail that may have arrived). The
            signal is emitted either way.
        """
        recipient_email = self.test_email if self.test_mode else company.get('email')

        def write() -> None:
            self.db.sending.mark_email_sent(
                company_id=company['company_id'],
                recipient_email=recipient_email,
                recipient_name=company.get('firma', 'Unknown'),
                status='failed',
                error_message=error_message[:500],
                profile_name=self.profile_name,
            )

        written = True
        if may_have_arrived(error_message):
            # Without its row the next campaign would mail the firm again.
            written = WorkerBase.record_delivery(self.db, write, journal_entry={
                'channel': 'email',
                'company_id': company.get('company_id'),
                'recipient_email': recipient_email,
                'profile_name': self.profile_name,
                'outcome': error_message,
            })
        else:
            try:
                write()
            except Exception as db_error:
                written = False
                logger.error(f"❌ Failed to save error to DB: {db_error}")
        # Outside the try on purpose. A dropped connection is ordinary in a
        # campaign that idles two minutes between sends, and when the emit sat
        # inside it every later failure vanished from the Active tab's counter
        # and its failed-items table while finished_stats still counted them.
        self.email_failed.emit(company, error_message)
        return written

    # ------------------------------------------------------------------
    # Parallel contact-form helpers (used when send_forms=True)
    # ------------------------------------------------------------------

    def _build_form_engine(self, db) -> ContactFormEngine:
        """Build a ContactFormEngine bound to *db* (a per-thread connection).

        Called once in __init__ for the availability sentinel and once per
        daemon thread with that thread's own dedicated connection.

        Args:
            db: The DB manager the engine's writes should go through.
        """
        return ContactFormEngine(
            sender=self._forms_sender,
            form_subject=self._forms_subject,
            timeout=self._forms_timeout,
            terminlink=self._forms_terminlink,
            campaign_dates=self.campaign_dates,
            db=db,
            profile_name=self.profile_name,
        )

    def _launch_form_thread(self, company: Dict) -> None:
        """Start a daemon thread that submits a contact form for *company*.

        Fire-and-forget while a slot is free; when all are taken the mail loop
        waits here, because a low delay would otherwise start forms faster than
        they finish. The reference is kept in _form_threads so run()'s finally
        can join the stragglers (bounded) before the worker is disposed, keeping
        their signal emits safe.
        """
        while not self._form_slots.acquire(timeout=0.5):
            if not self._running:
                return
        # Prune finished threads so the list doesn't grow across a long campaign
        self._form_threads = [th for th in self._form_threads if th.is_alive()]
        t = threading.Thread(
            target=self._send_form_in_slot,
            args=(dict(company),),  # shallow copy so mutations don't race
            daemon=True,
            name=f"form-{company.get('company_id', '?')}",
        )
        self._form_threads.append(t)
        t.start()
        logger.debug(f"Form thread started for company_id={company.get('company_id')}")

    def _send_form_in_slot(self, company: Dict) -> None:
        """Submit one form and give the slot back, whatever happened."""
        try:
            self._send_form_for_company(company)
        finally:
            self._form_slots.release()

    def _send_form_for_company(self, company: Dict) -> None:
        """Submit a contact form for one company — runs in a daemon thread.

        Tries to use form data already in the company dict (form_status='ready').
        If not ready, calls the analyzer inline.  Ki-text from the email is
        reused via company['ki_url_text'] which was set during AI generation.
        Results are emitted via form_sent / form_skipped / form_failed signals.
        """
        company_name = company.get('firma') or company.get('name', '?')

        # Each form daemon owns its DB connection + engine: connections are not
        # safe across threads, and a single shared one would corrupt
        # (PostgreSQL) under the per-company daemon fan-out. Opened
        # and closed per daemon so connections never accumulate across a campaign.
        daemon_db, own_db = WorkerBase.open_dedicated_db(self._shared_db)
        engine = self._build_form_engine(daemon_db)
        try:
            if company.get('form_status') != 'ready' and not self._analyze_inline(
                    company, company_name, daemon_db):
                return

            # Inject contact form templates into company dict
            for tmpl_key, tmpl_text in self._forms_templates.items():
                if not company.get(tmpl_key):
                    company[tmpl_key] = tmpl_text

            engine.prepare_template_variables(company)
            success, msg = engine.submit_form(company, lambda: self._stop_requested)
            if msg == STOPPED:
                logger.info(f"⏹️ Form not sent for {company_name}: {msg}")
                return

            # The caller starts a form only with an analyzer (see the send loop).
            if (not success and not may_have_arrived(msg)
                    and self._forms_analyzer is not None):
                # One retry after re-analyzing the form structure
                try:
                    result2 = self._forms_analyzer.analyze(company.get('website', ''), firm=company_name)
                    if result2.get('status') == 'ready':
                        company.update({
                            'form_action':      result2['form_action'],
                            'form_method':      result2['form_method'],
                            'form_fields':      result2['form_fields'],
                            'contact_page_url': result2['contact_page_url'],
                            # The homepage after redirects: the page's site counts as the firm's own.
                            'final_url':        result2.get('final_url'),
                        })
                        success, second = engine.submit_form(
                            company, lambda: self._stop_requested)
                        msg = msg if second == STOPPED else second
                except Exception as exc:
                    logger.warning(f"Form retry failed for {company_name}: {exc}")

            if success:
                engine.mark_sent(company)
                self._emit_form_sent(company)
                logger.info(f"✅ Form sent for {company_name}: {msg}")
            else:
                try:
                    engine.mark_failed(company, msg)
                except Exception as db_exc:
                    logger.error(
                        f"DB write failed after form failure for {company_name}: {db_exc}"
                    )
                self._emit_form_failed(company, msg)
                logger.warning(f"❌ Form failed for {company_name}: {shown_error(msg)}")

        except Exception as exc:
            logger.exception(f"Unhandled error in form thread for {company_name}: {exc}")
            self._emit_form_failed(company, str(exc))
        finally:
            if own_db is not None:
                daemon_db.disconnect()

    def _analyze_inline(self, company: Dict, company_name: str, daemon_db) -> bool:
        """Analyse the form of a firm that has none ready yet, in its form thread.

        When the privacy filter is out, nothing is known about the firm: the
        campaign pauses like the letter text and the same firm is
        analysed again after Resume; on Stop nothing is recorded. After the
        last mail there is nothing to pause, and any other failure skips the
        form (``analyze_error``), as before.

        Args:
            company: The firm; on success it gets the form's data.
            company_name: Its name, for the log and the privacy filter.
            daemon_db: The form thread's own connection.

        Returns:
            True when the form is ready to be submitted.
        """
        analyzer = self._forms_analyzer
        if analyzer is None:
            logger.debug(f"No analyzer for {company_name}, skipping form")
            self._emit_form_skipped(company, 'no_analyzer')
            return False
        website = company.get('website', '')
        while True:
            try:
                result = analyzer.analyze(website, firm=company_name)
                daemon_db.forms.upsert_contact_form(
                    company.get('company_id'), {**result, 'website': website})
                break
            except Exception as exc:
                if not (self._filter_out(exc) and self._running):
                    logger.warning(f"Form inline analyze failed for {company_name}: {exc}")
                    self._emit_form_skipped(company, 'analyze_error')
                    return False
                self._pause_for_the_filter(exc)
                if not self._wait_for_resume():
                    return False  # stopped, or the run ended: nothing recorded
        if result.get('status') != 'ready':
            reason = result.get('status', 'no_form')
            logger.info(f"Form not ready for {company_name}: {reason}")
            self._emit_form_skipped(company, reason)
            return False
        company.update({
            'form_status':      'ready',
            'form_action':      result['form_action'],
            'form_method':      result['form_method'],
            'form_fields':      result['form_fields'],
            'contact_page_url': result['contact_page_url'],
            # The homepage after redirects: the page's site counts as the firm's own.
            'final_url':        result.get('final_url'),
        })
        return True

    @staticmethod
    def _filter_out(exc: Exception) -> TypeGuard[LLMError]:
        """True when the privacy filter is on and cannot load its model."""
        return isinstance(exc, LLMError) and exc.kind is ErrorKind.PRIVACY_GATE

    def _pause_for_the_filter(self, exc: LLMError) -> None:
        """Pause the run for a form thread whose analysis met the filter out.

        Once per pause: a run that is already paused, by another form thread
        or for another reason, is left as it is.
        """
        with self._pause_lock:
            if self._paused:
                return
            self._pause_for_the_ai(exc)

    def _wait_for_resume(self) -> bool:
        """Block a form thread while the run is paused.

        Returns:
            True when the run was resumed, False when it was stopped or ended.
        """
        while self._running and self._paused:
            self._resume_event.wait(0.5)
        return self._running

    def _safe_emit(self, signal, *args) -> None:
        """Emit a signal from a form daemon, ignoring a disposed-worker race.

        If this worker's C++ object was already deleted (daemon outlived the
        join window), the emit raises RuntimeError; the result is already
        persisted to the DB by the caller, so dropping the live UI signal is
        safe.
        """
        try:
            signal.emit(*args)
        except RuntimeError:
            logger.debug("Form signal dropped — worker already disposed")

    def _emit_form_sent(self, company: Dict) -> None:
        with self._form_stats_lock:
            self._form_sent += 1
            s, sk, f = self._form_sent, self._form_skipped, self._form_failed
        self._safe_emit(self.form_sent, company)
        self._safe_emit(self.form_stats_update, s, sk, f)

    def _emit_form_skipped(self, company: Dict, reason: str) -> None:
        with self._form_stats_lock:
            self._form_skipped += 1
            s, sk, f = self._form_sent, self._form_skipped, self._form_failed
        self._safe_emit(self.form_skipped, company, reason)
        self._safe_emit(self.form_stats_update, s, sk, f)

    def _emit_form_failed(self, company: Dict, error: str) -> None:
        with self._form_stats_lock:
            self._form_failed += 1
            s, sk, f = self._form_sent, self._form_skipped, self._form_failed
        self._safe_emit(self.form_failed, company, error)
        self._safe_emit(self.form_stats_update, s, sk, f)

    def run(self):
        """
        Main worker loop — fully sequential:
          1. Generate AI text (blocking, same thread)
          2. Send email
          3. Wait delay
        No background threads, no queue.  stop() is always respected.
        """
        self._running = True
        self.start_time = datetime.now()
        self.gemini_stats = {'generated': 0, 'failed': 0, 'skipped': 0}
        self._unknown_outcomes = UnknownOutcomes()
        self._not_taken = NotTakenInARow()
        self._ai_failures = AIFailuresInARow()
        stats: dict = {}
        own_db = None
        try:
            # Dedicated DB connection for this worker thread's writes
            # (mark_email_sent, stats). Form daemons open their own separately.
            self.db, own_db = WorkerBase.open_dedicated_db(self._shared_db)

            letter1 = self.campaign_dates.get('letter_1_date')
            letter2 = self.campaign_dates.get('letter_2_date')
            letter1_str = letter1.strftime('%d.%m.%Y') if hasattr(letter1, 'strftime') else str(letter1)
            letter2_str = letter2.strftime('%d.%m.%Y') if hasattr(letter2, 'strftime') else str(letter2)

            logger.info(f"🚀 Email campaign started with {len(self.companies)} companies")
            if self.test_mode:
                logger.info(f"🧪 Test Mode: {self.test_email}")
            logger.info(f"📧 Letter dates: {letter1_str} / {letter2_str}")
            self.status_changed.emit("Campaign started")

            # ── Campaign-level SMTP gate ────────────────────────────────────────
            # Whether this sender is accepted is a property of the profile, not
            # of the company, so it is settled once — before any AI text or PDF
            # is produced for a mail that cannot leave the building.
            blocker = self._smtp_preflight()
            if blocker:
                logger.error(f"❌ Campaign aborted before the first email: {blocker}")
                # Names the transport, because the fix lives in a different
                # place for each: the firm's SMTP fields, or Settings ▸ Delivery
                # plus the domain's DKIM records in DNS.
                self.status_changed.emit(
                    f"⚠️ {mail_sender.backend_of(self.smtp_config)} refused "
                    f"this sender: {blocker}"
                )
                stats = {
                    'total': len(self.companies),
                    'sent': 0,
                    'failed': 0,
                    'duration': (datetime.now() - self.start_time).total_seconds() / 60,
                    'ai_generated': 0,
                    'ai_failed': 0,
                    'ai_skipped': 0,
                    'error': True,
                }
                return

            base_delay = int(self.settings.get('delay_between_emails', 120))

            # ── Campaign-level AI gate ──────────────────────────────────────────
            # The template set is fixed for the whole campaign, so whether the AI
            # paragraph is needed at all is decided once here — not per company.
            # No {ki_url_text} anywhere → no Gemini calls, no AI failures blocking
            # sends for text nothing would render.
            # A firm in e-mail-only mode has companies without a website, and
            # the AI paragraph is generated by crawling that website — there is
            # nothing to personalise from. The mode is the only KI switch there
            # is, and it turns it off silently for the whole run.
            if self.ai_enabled and not allows_ki_text(self.lead_mode):
                self.ai_enabled = False
                logger.info(
                    "🚫 Mode 'e-mail only' — AI personalization off for this campaign"
                )
            elif self.ai_enabled and self.gemini_service:
                try:
                    ai_needed = bool(self._load_ai_templates())
                except Exception as e:
                    # Templates unreadable — keep AI on and let the existing
                    # per-company handling deal with it rather than silently
                    # dropping personalization.
                    logger.warning(f"⚠️ AI template check failed: {e} — keeping AI enabled")
                    ai_needed = True
                if not ai_needed:
                    self.ai_enabled = False
                    logger.info(
                        "🚫 No {ki_url_text} token in any template — "
                        "AI personalization skipped for this campaign"
                    )

            for i, company in enumerate(self.companies):

                # ── Stop check ──────────────────────────────────────────────────
                if not self._running:
                    break

                # ── Pause wait ──────────────────────────────────────────────────
                if self._paused:
                    self._resume_event.wait()  # blocks until resume() or stop()
                    if not self._running:
                        break

                # ── Profile check ───────────────────────────────────────────────
                # Before the AI call and the letters: no firm can be mailed.
                self.stopped_because = self._profile_problem()
                if self.stopped_because:
                    break

                company_name = company.get('firma', 'company')
                company_start = time.time()  # track time for dynamic delay
                # One address for the whole firm: the DNS check, the mail and
                # every record, also for a row that stored a list of them.
                company['email'] = first_address(company.get('email'))
                self.status_changed.emit(f"Processing {company_name}…")

                # ── Dead domain ─────────────────────────────────────────────────
                # Before the AI call, so a firm that cannot be mailed costs a DNS
                # query rather than a page fetch, a Gemini call and a bounce.
                if self._skip_dead_domain(company):
                    self.progress.emit(i + 1, len(self.companies))
                    continue

                # ── AI generation (synchronous, blocking) ──────────────────────
                if self.ai_enabled and self.gemini_service and self._running:
                    outcome = self._ki_text(company, company_name)
                    if outcome == "stopped":
                        break
                    if outcome in ("failed", "left"):
                        continue

                if not self._running:
                    break

                # ── Send email ──────────────────────────────────────────────────
                # Composition, delivery and recording are three separate failure
                # domains: only delivery is retried, and recording runs after it
                # so a database fault can never re-send a delivered message.
                company['_bcc_copy'] = bcc_copy_due(i, len(self.companies))
                _smtp_sent, _outgoing, _smtp_error = self._deliver(company)
                if self.stopped_because or _smtp_error is None:
                    break  # no failed row: this firm stays as sendable as the rest

                if _smtp_sent:
                    with self._stats_lock:
                        self.sent_count += 1
                    self.email_sent.emit(company)
                    logger.info(f"✅ Sent to {company_name} (ID: {company['company_id']})")
                    self._record_sent(company, _outgoing)
                    self._forget_ki_text_days(company)
                elif _smtp_error == LEFT_SENDABLE:
                    with self._stats_lock:
                        self.left_count += 1
                else:
                    with self._stats_lock:
                        self.failed_count += 1
                    logger.error(f"❌ Failed {company_name}: {_smtp_error}")
                    self._save_failed(company, _smtp_error or "Unknown error")
                if _smtp_error != LEFT_SENDABLE:
                    self._pause_in_an_outage(_smtp_sent, _smtp_error)
                if i < len(self.companies) - 1:  # nothing left to pause for after the last
                    self._pause_when_throttled(_smtp_sent, _smtp_error == LEFT_SENDABLE)

                # ── Progress & inter-email delay ────────────────────────────────
                self.progress.emit(i + 1, len(self.companies))

                # Launch contact-form in parallel during the delay. Blocks only when
                # every form slot is taken (see _launch_form_thread).
                if self.send_forms and _smtp_sent and self._forms_analyzer is not None:
                    self._launch_form_thread(company)

                # Paused: the wait at the top of the loop takes over, and the
                # countdown would hide why it paused.
                if i < len(self.companies) - 1 and self._running and not self._paused:
                    # Dynamic delay: subtract elapsed processing time (AI + send) from
                    # configured delay. The loop is sequential, so a delay of 0 still
                    # waits for the AI text: the next firm starts when this one is done.
                    jitter = random.randint(-int(base_delay * 0.15), int(base_delay * 0.15))
                    actual_delay = base_delay + jitter
                    elapsed = int(time.time() - company_start)
                    remaining = max(0, actual_delay - elapsed)
                    if remaining > 0:
                        self.status_changed.emit(f"Next email in {remaining}s… (processing took {elapsed}s)")
                        self.delay_started.emit(remaining)
                        self.sleep_interruptible(remaining)
                    elif actual_delay > 0:
                        self.status_changed.emit(f"Sending next immediately (processing took {elapsed}s ≥ {actual_delay}s delay)")

            # ── Finished ────────────────────────────────────────────────────────
            stats = {
                'total': len(self.companies),
                'sent': self.sent_count,
                'failed': self.failed_count,
                'left': self.left_count,
                'ai_left': self.ai_left_count,
                'duration': (datetime.now() - self.start_time).total_seconds() / 60,
                'ai_generated': self.gemini_stats['generated'],
                'ai_failed': self.gemini_stats['failed'],
                'ai_skipped': self.gemini_stats['skipped'],
                'stopped_because': self.stopped_because,
            }
            if self.stopped_because:
                logger.error(f"❌ Campaign stopped: {self.stopped_because}")
                self.status_changed.emit(f"⚠️ Campaign stopped: {self.stopped_because}")
            else:
                self._report_done()
        except Exception:
            logger.exception("Unhandled exception in email campaign worker")
            stats = {
                'total': len(self.companies),
                'sent': self.sent_count,
                'failed': self.failed_count,
                'left': self.left_count,
                'ai_left': self.ai_left_count,
                'duration': (datetime.now() - self.start_time).total_seconds() / 60,
                'ai_generated': self.gemini_stats.get('generated', 0),
                'ai_failed': self.gemini_stats.get('failed', 0),
                'ai_skipped': self.gemini_stats.get('skipped', 0),
                'error': True,
            }
            self.status_changed.emit("Campaign failed with error")
        finally:
            self._running = False
            # Wait for fire-and-forget contact-form daemons before this worker is
            # disposed — they emit Qt signals on it, and a signal emitted after
            # the C++ object is deleted raises "wrapped C/C++ object ... deleted".
            self._join_form_threads()
            if own_db is not None:
                own_db.disconnect()
            self.db = self._shared_db
            self.finished_stats.emit(stats)

    def _report_done(self) -> None:
        """Log and show the end of a run, and the firms it left sendable.

        Firms the mail server did not take (``left``) and firms without an AI
        text today (``ai_left``) each get their line.
        """
        left, ai_left = self.left_count, self.ai_left_count
        logger.info(
            f"✅ Campaign done. Sent: {self.sent_count}, Failed: {self.failed_count}, "
            f"Left sendable: {left}, left without AI text: {ai_left}"
            + (" (Reschedule in the Scheduled tab picks them up)" if left or ai_left else "")
        )
        if left:
            self.status_changed.emit(tr(K.campaign.completed_with_left, left=left))
        if ai_left:
            self.status_changed.emit(tr(K.campaign.completed_with_ai_left, left=ai_left))
        if not (left or ai_left):
            self.status_changed.emit("Campaign completed")

    def _skip_dead_domain(self, company: Dict) -> bool:
        """Record a firm whose domain cannot receive mail, instead of mailing it.

        The failed row is what keeps the firm out of this profile's later
        campaigns, and a successful send to it would clear the row again.

        Args:
            company: The company about to be processed.

        Returns:
            True when the company was recorded as failed and must be skipped.
            Always False in test mode, where the mail goes to the test address.
        """
        if self.test_mode:
            return False
        address = company.get('email') or ''
        if mail_domain.domain_accepts_mail(address):
            return False
        reason = f"No mail server for {address.rsplit('@', 1)[-1]}, nothing was sent"
        logger.warning(f"⏭️ {company.get('firma', 'company')}: {reason}")
        with self._stats_lock:
            self.failed_count += 1
        self.status_changed.emit(f"⏭️ {reason}")
        self._save_failed(company, reason)
        return True

    def _join_form_threads(self, timeout: float = 90.0) -> None:
        """Wait (bounded) for in-flight contact-form daemons to finish.

        The daemons are fire-and-forget but emit signals on this worker. Joining
        here keeps the worker alive until they are done, so their final emits land
        on a live object. The total wait is capped by *timeout* so a hung
        submission cannot block campaign completion forever — the emit helpers are
        guarded as a backstop for any straggler that exceeds it.
        """
        alive = [t for t in self._form_threads if t.is_alive()]
        if not alive:
            return
        logger.info(f"⏳ Waiting for {len(alive)} contact-form thread(s) to finish…")
        deadline = time.monotonic() + timeout
        for t in alive:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            t.join(remaining)
        still = [t.name for t in self._form_threads if t.is_alive()]
        if still:
            logger.warning(
                f"Contact-form thread(s) still running after {timeout:.0f}s: {still}"
            )
    
    def _load_ai_templates(self) -> Dict[str, str]:
        """Load and cache templates that contain {ki_url_text} (called once per campaign).

        For scheduled campaigns, uses the frozen ``_templates`` dict from
        ``campaign_settings`` (snapshot taken at schedule time).  Falls back to
        reading from disk for immediate (non-scheduled) campaigns.
        """
        if self._ai_templates is not None:
            return self._ai_templates

        snapshot: Dict[str, str] = self.settings.get('_templates') or {}
        if snapshot:
            self._ai_templates = {
                name: content
                for name, content in snapshot.items()
                if isinstance(content, str) and uses_ki_token(content)
            }
            self._ki_language = self._resolve_ki_language()
            logger.info(
                f"📄 AI templates loaded from snapshot: {list(self._ai_templates.keys())}"
                f" (language={self._ki_language or 'german'})"
            )
            return self._ai_templates

        # No snapshot — read live from disk (immediate campaigns).
        loader = TemplateLoader()
        profile = self.pdf_profile_name or self.profile_name
        all_templates = loader.get_all_templates(profile)
        self._ai_templates = {
            name: content
            for name, content in all_templates.items()
            if uses_ki_token(content)
        }
        self._ki_language = self._resolve_ki_language()
        logger.info(
            f"📄 AI templates cached from disk: {list(self._ai_templates.keys())}"
            f" (language={self._ki_language or 'german'})"
        )
        return self._ai_templates

    def _resolve_ki_language(self) -> Optional[str]:
        """Return the AI-paragraph language from the {ki_url_text:LANG} token.

        Prefers the email_1 template (the user-facing first letter); falls back
        to any other AI template that names a language. Returns None for the
        default German behaviour.
        """
        templates = self._ai_templates or {}
        ordered = []
        if 'email_1' in templates:
            ordered.append(templates['email_1'])
        ordered.extend(c for n, c in templates.items() if n != 'email_1')
        for content in ordered:
            lang = ki_language(content)
            if lang:
                return lang
        return None

    def _get_ki_language(self) -> Optional[str]:
        """Lazily resolve and return the AI-paragraph language (cached)."""
        self._load_ai_templates()  # warms the cache and sets self._ki_language
        return self._ki_language

    def _pdf_count(self) -> int:
        """Return how many PDF letters (0/1/2) to attach, clamped to range.

        0 = no PDF, 1 = letter_1 only, 2 = both. Read from the campaign
        settings snapshot so a mid-session profile switch cannot affect it.
        """
        try:
            count = int(self.settings.get('pdf_count', 2))
        except (TypeError, ValueError):
            count = 2
        return max(0, min(2, count))

    def _smtp_preflight(self) -> Optional[str]:
        """Check this profile's sender will be accepted, before mail 1 is built.

        Composition is the expensive half of a send: a page fetch, a Gemini
        call and two PDFs per company. When the relay refuses the profile's
        From-address it refuses every company equally, so paying that cost per
        company to learn the same thing six times over is pure waste — the
        customer run of 03.09.2026 spent 4.2 minutes and six AI generations to
        end with "Sent: 0, Failed: 6". One throwaway MAIL FROM/RCPT TO answers
        it in a second, and sends nothing.

        What is probed depends on the backend (``shared.mail_sender.verify``):
        SMTP walks a throwaway MAIL FROM/RCPT TO, Amazon SES asks whether the
        account may send and whether this profile's sender is a verified
        identity. The second matters more, because the SES switch is app-wide
        and only a fraction of the 86 sender domains may be verified yet.

        A probe that merely cannot complete — server unreachable, 4xx, a
        dropped connection — is not an answer and must not stop the campaign:
        those are exactly the conditions the per-mail retries exist for.

        Returns:
            An operator-facing reason to abort, or None to go ahead.
        """
        transport = mail_sender.backend_of(self.smtp_config)
        try:
            mail_sender.verify(
                self.smtp_config,
                self.test_email if self.test_mode else None,
            )
        except Exception as exc:
            if is_transient_send_error(exc):
                logger.warning(
                    f"⚠️ {transport} preflight could not complete: {exc} "
                    f"— starting anyway, the per-mail retries will deal with it"
                )
                return None
            return str(exc)
        return None

    def _deliver(
        self, company: Dict
    ) -> tuple[bool, Optional[OutgoingEmail], Optional[str]]:
        """Send to one firm; when the account paused the run, again on Resume.

        Args:
            company: The company being mailed.

        Returns:
            As :meth:`_send_with_retries`. *error* is None only after Stop.
        """
        result = self._send_with_retries(company)
        # None while still running: paused for the account, nothing went out.
        while result[2] is None and self._running and not self.stopped_because:
            self._resume_event.wait()
            if not self._running:
                break
            result = self._send_with_retries(company)
        return result

    def _pause_for_the_account(self, exc: Exception) -> None:
        """Pause the run for a failure no firm can get past, and say why.

        Args:
            exc: The login rejected, the quota used up, the certificate
                untrusted, STARTTLS or AUTH no longer offered, or the server
                not reached in any attempt.
        """
        # Paused first: its own status line would hide the reason. The wording
        # has to match the cause: telling the user their login was rejected
        # when the 24-hour SES quota ran out sends them to the wrong page. Only
        # the quota frees up by itself; the login and the server cannot be
        # changed while the campaign runs, so those texts advise Stop.
        if isinstance(exc, ssl.SSLCertVerificationError):
            text = K.campaign.paused_untrusted_certificate
        elif security_not_offered(exc):
            text = K.campaign.paused_no_tls_or_auth
        elif isinstance(exc, SendingQuotaExhausted):
            text = K.campaign.paused_quota_used_up
        elif isinstance(exc, smtplib.SMTPAuthenticationError):
            text = K.campaign.paused_login_rejected
        else:
            text = K.campaign.paused_not_delivered
        logger.error(f"❌ Pausing the campaign ({text}): {exc}")
        self.pause()
        self.status_changed.emit(tr(text, detail=exc))

    def _pause_when_throttled(self, delivered: bool, left: bool) -> None:
        """Pause when the last firms in a row were all left sendable.

        Args:
            delivered: Whether this firm's mail went out.
            left: Whether the server would not take it in three attempts.
        """
        if not self._not_taken.note(delivered, left):
            return
        count = self._not_taken.in_a_row
        logger.error(f"❌ Pausing the campaign — {count} firms in a row left sendable")
        self.pause()
        self.status_changed.emit(tr(K.campaign.paused_not_taken_in_a_row, count=count))

    def _pause_in_an_outage(self, delivered: bool, error: Optional[str]) -> None:
        """Pause when the last sends in a row all may or may not have arrived.

        Args:
            delivered: Whether this firm's mail went out.
            error: Its error text otherwise.
        """
        if not self._unknown_outcomes.note(delivered, error) or not may_have_arrived(error):
            return
        count = self._unknown_outcomes.in_a_row
        logger.error(f"❌ Pausing the campaign — {count} unknown outcomes in a row")
        self.pause()
        self.status_changed.emit(tr(K.campaign.paused_unknown_outcomes, count=count))

    def _send_with_retries(
        self, company: Dict
    ) -> tuple[bool, Optional[OutgoingEmail], Optional[str]]:
        """Compose one email, then deliver it with bounded retries.

        Composition is never retried: nothing has been sent, and a missing
        address or an unwritable PDF directory fails identically next time.
        Delivery is retried only while the server might answer differently.

        Args:
            company: The company being mailed.

        Returns:
            ``(delivered, outgoing, error)``. *outgoing* is None only when
            composition failed; *error* is empty on success and None when Stop
            ended the retries, or the account or a server that could not be
            reached paused the run: nothing was delivered. ``LEFT_SENDABLE``
            when the server would not take this one mail: nothing was
            delivered, no failed row is written. When it failed
            because of the profile, ``stopped_because`` is set: the run ends.
        """
        company_name = company.get('firma', 'company')
        try:
            outgoing = self.compose_email(company)
        except Exception as exc:
            logger.error(f"❌ Could not build the email for {company_name}: {exc}")
            # A rename also breaks the letters, with an error of their own. A
            # missing letterhead stops every firm alike: none is filed failed.
            profile_wide = isinstance(exc, SignatureUnreadable) or (
                isinstance(exc, LetterDefect) and exc.about_the_profile)
            self.stopped_because = str(exc) if profile_wide else self._profile_problem()
            return False, None, str(exc)

        delivered, error = self._hand_over(company_name, outgoing)
        return delivered, outgoing, error

    def _hand_over(self, company_name: str, outgoing: OutgoingEmail) -> tuple[bool, Optional[str]]:
        """Deliver a composed mail, trying again while nothing can have arrived.

        Args:
            company_name: The firm, for the log.
            outgoing: Its composed mail.

        Returns:
            ``(delivered, error)`` as :meth:`_send_with_retries` returns them.
        """
        # None after the last attempt: then the run pauses (see below).
        for attempt, wait in enumerate((*_SMTP_RETRY_DELAYS, None)):
            try:
                outgoing.provider_message_id = mail_sender.send_with_backoff(
                    self.smtp_config, outgoing.msg,
                    is_stopped=lambda: not self._running,
                )
                return True, ''
            except _PAUSE_CAMPAIGN as exc:
                self._pause_for_the_account(exc)
                return False, None
            except DeliveryUnknownError as exc:  # its text is the note to store
                return False, str(exc)
            except Exception as exc:
                if security_not_offered(exc):  # no firm can be mailed: nothing went out
                    self._pause_for_the_account(exc)
                    return False, None
                if not is_transient_send_error(exc):
                    logger.error(f"❌ Permanent delivery error for {company_name}: {exc}")
                    return False, repr(exc)
                if not self._running:  # Stop ended a wait inside the attempt
                    return False, None
                if wait is None:
                    return self._out_of_attempts(company_name, exc)
                logger.warning(
                    f"SMTP attempt {attempt + 1} failed for {company_name}: {exc} "
                    f"— retrying in {wait}s"
                )
                self.status_changed.emit(f"SMTP error, retry {attempt + 2}/3 in {wait}s…")
                # The Silent BCC copy may have gone with this attempt: one per firm.
                del outgoing.msg['BCC']
                self.sleep_interruptible(wait)
                if not self._running:
                    return False, None
        return False, None  # not reached: the last attempt always returns

    def _out_of_attempts(self, company_name: str, exc: Exception) -> tuple[bool, Optional[str]]:
        """After the last attempt: nothing went out, and no firm is filed failed.

        Args:
            company_name: The firm, for the log.
            exc: What the last attempt raised.

        Returns:
            As :meth:`_hand_over`: None when the run paused, else ``LEFT_SENDABLE``.
        """
        if fails_for_every_firm(exc):
            # Every firm after this one would fail the same way. Paused, this
            # firm is mailed once the server answers again.
            self._pause_for_the_account(exc)
            return False, None
        logger.warning(
            f"⏭️ {company_name} left sendable: the server did not take this mail in "
            f"three attempts ({exc!r}). Nothing was sent; it stays reserved for this campaign "
            f"until Reschedule in the Scheduled tab picks it up"
        )
        return False, LEFT_SENDABLE

    def compose_email(self, company: Dict) -> OutgoingEmail:
        """Build one ready-to-send email — no network, no database.

        Orchestrates: validation → greeting → AI rendering → PDF generation →
        MIME build. Kept separate from delivery so a retry re-sends the same
        message instead of regenerating it, and so file errors here are never
        mistaken for network errors there.

        Args:
            company: The company being mailed.

        Returns:
            The composed message and the fields needed to record it.

        Raises:
            ValueError: No usable recipient address, or a body no recipient
                may see (see :meth:`_verify_body_is_sendable`).
            OSError: PDF generation or file access failed.
        """
        # ── Early validation (fail fast, before any heavy work) ──────────────
        # One recipient, also for a row that stored a list of addresses.
        original_email = first_address(company.get('email'))
        recipient_email = self.test_email if self.test_mode else original_email
        if not recipient_email:
            raise ValueError(
                f"No email address for {company.get('firma', 'unknown')} "
                f"(company_id={company.get('company_id')})"
            )

        if self.test_mode:
            logger.info(f"🧪 TEST MODE: Redirecting {original_email} → {self.test_email}")

        letter1_str, letter2_str = self._get_letter_date_strings()
        self._build_greeting(company)
        self._render_ai_templates(company)

        email_body   = company.get('email_1_body', '')
        letter1_body = company.get('letter_1_body', '')
        letter2_body = company.get('letter_2_body', '')
        raw_subject = self.settings.get('email_subject', "Zusammenarbeit und Vereinbarung eines Zoom-Meetings")
        subject = TemplateEngine().render(raw_subject, company)
        recipient_name = company.get('firma', '')

        pdf_count = self._pdf_count()
        self._verify_body_is_sendable(company, email_body, letter1_body, letter2_body, pdf_count)
        pdf_paths = self._generate_pdfs(company, letter1_body, letter2_body, pdf_count)
        try:
            msg = self._build_mime(
                company, recipient_email, original_email, subject,
                email_body, pdf_paths, letter1_str, letter2_str,
            )
        finally:
            # In the message now; a retry re-sends the message, not the files.
            discard_generated_pdfs(pdf_paths)

        return OutgoingEmail(
            msg=msg,
            recipient_email=recipient_email,
            recipient_name=recipient_name,
            pdf_count=pdf_count,
            letter1_str=letter1_str,
            letter2_str=letter2_str,
        )

    # ── compose_email helpers ────────────────────────────────────────────────

    def _verify_body_is_sendable(
        self,
        company: Dict,
        email_body: str,
        letter1_body: str,
        letter2_body: str,
        pdf_count: int,
    ) -> None:
        """Refuse to compose a mail whose text no recipient may see.

        The email body is the one part of the message with no gate of its own.
        PDF letters are checked by :mod:`workers.letter_diagnostics`, but a
        campaign with ``pdf_count = 0`` never opens a report, and a company
        whose content generation failed arrives here as the raw database dict
        with no ``email_1_body`` at all — ``DesktopAppAdapter.prepare_companies``
        keeps the original dict when the generator raises. Both cases used to
        produce an empty message that was delivered and recorded as ``sent_1``.

        Raising is the whole point: ``_send_with_retries`` turns an exception
        from composition into a failed row carrying this message, so the firm is
        left untouched and the campaign log says which profile to fix.

        Args:
            company: The company being mailed.
            email_body: The rendered email body about to be sent.
            letter1_body: Rendered body of the first PDF letter.
            letter2_body: Rendered body of the second PDF letter.
            pdf_count: How many letters will actually be attached (0/1/2);
                bodies beyond that count are never rendered and not checked.

        Raises:
            ValueError: The body is empty, or still holds the template seed text.
        """
        who = f"{company.get('firma', 'unknown')} (company_id={company.get('company_id')})"

        if not email_body.strip():
            raise ValueError(
                f"Empty email body for {who} — content generation produced "
                f"nothing usable, so nothing was sent"
            )

        attached = [('email_1', email_body)]
        if pdf_count >= 1:
            attached.append(('letter_1', letter1_body))
        if pdf_count >= 2:
            attached.append(('letter_2', letter2_body))

        for template_name, text in attached:
            if _TEMPLATE_SEED_TEXT in text:
                raise ValueError(
                    f"Template placeholder text in {template_name} for {who} — "
                    f"fill in the '{template_name}' template of profile "
                    f"'{self.profile_name}' before sending"
                )

    def _get_letter_date_strings(self) -> tuple[str, str]:
        """Return (letter1_str, letter2_str) in DD.MM.YYYY format, with fallbacks."""
        from datetime import date as _date, timedelta as _td
        letter1 = self.campaign_dates.get('letter_1_date')
        letter2 = self.campaign_dates.get('letter_2_date')
        if not hasattr(letter1, 'strftime'):
            logger.warning("letter_1_date missing from campaign_dates, using fallback (-28 days)")
        if not hasattr(letter2, 'strftime'):
            logger.warning("letter_2_date missing from campaign_dates, using fallback (-14 days)")
        s1 = letter1.strftime('%d.%m.%Y') if hasattr(letter1, 'strftime') else (_date.today() - _td(days=28)).strftime('%d.%m.%Y')
        s2 = letter2.strftime('%d.%m.%Y') if hasattr(letter2, 'strftime') else (_date.today() - _td(days=14)).strftime('%d.%m.%Y')
        return s1, s2

    def _build_greeting(self, company: Dict) -> None:
        """Fill anrede_short / anrede_title / anrede_line and other template variables in-place."""
        ceo_gender    = company.get('ceo_gender', '') or company.get('anrede', '')
        ceo_last_name = company.get('ceo_last_name', '') or company.get('nachname', '')
        # The salutation sometimes lands in the name column with nothing else.
        # Judge the FULL name, never the last token alone: "Volkmar Herr" is a
        # real person whose surname happens to be Herr, and "Sehr geehrter Herr
        # Herr," is the correct way to address him.
        full_ceo_name = (company.get('ceo_name') or '').strip()
        if not is_usable_person_name(full_ceo_name or ceo_last_name):
            ceo_last_name = ''
        titel         = company.get('titel', '').strip()
        firma         = company.get('firma') or ''

        # A known name with an unknown gender is addressed neutrally rather
        # than as "Herr": defaulting there calls every woman whose row lacks
        # the field a man. Ordinary in the e-mail-only lead mode, where the
        # gender is usually missing because it is read off the website.
        # Matches ContentGenerator._format_anrede_line, which renders the body.
        greeting = gendered_salutation(ceo_gender)

        if not company.get('anrede_short'):
            if greeting and ceo_last_name:
                company['anrede_short'] = f"{ceo_gender.strip()} {ceo_last_name}"
            else:
                company['anrede_short'] = f"Team {firma}" if firma else "Damen und Herren"

        if not company.get('anrede_title'):
            company['anrede_title'] = greeting or 'Sehr geehrte'

        if not company.get('anrede_line'):
            if greeting and ceo_last_name:
                suffix = f"{titel} {ceo_last_name}" if titel else ceo_last_name
                company['anrede_line'] = f"{greeting} {suffix},"
            else:
                company['anrede_line'] = "Sehr geehrte Damen und Herren,"

        # Ensure basic fields exist (prevents KeyError in templates)
        for field in ['vorname', 'nachname', 'titel', 'firma', 'strasse', 'plz', 'ort']:
            if field not in company or company[field] is None:
                company[field] = ''

        # Letter date objects for template engine
        if not company.get('datum_schreiben_1'):
            if d := self.campaign_dates.get('letter_1_date'):
                company['datum_schreiben_1'] = d
        if not company.get('datum_schreiben_2'):
            if d := self.campaign_dates.get('letter_2_date'):
                company['datum_schreiben_2'] = d

        if not company.get('terminlink'):
            company['terminlink'] = self.settings.get('terminlink') or ''

        # PDF attachment count → template conditionals (used when AI templates are
        # re-rendered from the company dict, so {if has_pdf_2} etc. stay correct).
        pdf_count = self._pdf_count()
        company['pdf_count'] = pdf_count
        company['has_pdf_1'] = pdf_count >= 1
        company['has_pdf_2'] = pdf_count >= 2

        logger.debug(
            f"✅ Template variables ready: anrede_short={company.get('anrede_short')}, "
            f"terminlink={str(company.get('terminlink', ''))[:30]}..."
        )

    def _render_ai_templates(self, company: Dict) -> None:
        """Re-render cached AI templates with ki_url_text and store results in company in-place."""
        if not (self.ai_enabled and company.get('ki_url_text')):
            return
        try:
            engine = TemplateEngine()
            ai_templates = self._load_ai_templates()
            rendered_count = 0
            for template_name, template_content in ai_templates.items():
                try:
                    company[f'{template_name}_body'] = engine.render_template(
                        template_name, template_content, company)
                    rendered_count += 1
                except Exception as e:
                    logger.warning(f"⚠️ Failed to render {template_name} with AI: {e}")
            logger.info(f"✅ Re-rendered {rendered_count} AI templates")
        except Exception as e:
            logger.warning(f"⚠️ AI template rendering failed: {e}, using pre-rendered content")

    def _generate_pdfs(
        self, company: Dict, letter1_body: str, letter2_body: str, pdf_count: int
    ) -> list[str]:
        """Build a date-stamped company copy and generate the requested PDF letters.

        Args:
            pdf_count: How many letters to attach (0/1/2). 0 returns no PDFs;
                1 returns only letter_1; 2 returns both.

        Returns:
            List of generated PDF paths (length == pdf_count).

        Raises:
            OSError: on any PDF generation failure (non-retryable by the caller).
        """
        from datetime import date as _date, timedelta as _td

        if pdf_count <= 0:
            return []

        os.makedirs(self.pdf_dir, exist_ok=True)

        company_for_pdf = company.copy()
        company_for_pdf['letter_1_body'] = letter1_body
        company_for_pdf['letter_2_body'] = letter2_body

        # Convert date/None → datetime for PDF generator
        def _to_datetime(date_obj, fallback_days: int):
            if hasattr(date_obj, 'strftime'):
                return datetime.combine(date_obj, datetime.min.time())
            return datetime.combine(_date.today() - _td(days=fallback_days), datetime.min.time())

        company_for_pdf['datum_schreiben_1'] = _to_datetime(
            self.campaign_dates.get('letter_1_date'), 28
        )
        company_for_pdf['datum_schreiben_2'] = _to_datetime(
            self.campaign_dates.get('letter_2_date'), 14
        )

        address_override = (self.settings.get('_templates') or {}).get('address')
        # One report per company. A blocking finding raises LetterDefect, which
        # is deliberately NOT caught here: composition failures must reach
        # _save_failed with their message intact, so the campaign log and the
        # failed-items table say what is wrong and where to fix it, rather than
        # a letter with no letterhead going out to a real recipient.
        report = new_report(company_for_pdf)
        try:
            pdf1_path, pdf2_path = generate_pdf_letters(
                company_for_pdf,
                self.pdf_dir,
                profile_name=self.pdf_profile_name,
                snapshot_dir=self.snapshot_dir,
                address_override=address_override,
                report=report,
                app_config=self.config,
            )
        except LetterDefect:
            raise
        except OSError:
            raise
        except Exception as pdf_err:
            raise OSError(f"PDF generation failed: {pdf_err}") from pdf_err

        # Accepted, but not perfect — say so once per company.
        for issue in report.warnings:
            self.status_changed.emit(
                f"⚠️ {company_for_pdf.get('firma', '')}: {issue.message}"
            )

        # Attach only as many letters as requested (letter_1 first). Both were
        # generated regardless, so the one not attached goes here.
        if pdf_count == 1:
            discard_generated_pdfs([pdf2_path])
            return [pdf1_path]
        return [pdf1_path, pdf2_path]

    def _profile_problem(self) -> str:
        """Why no mail of this run can be built right now, or an empty string."""
        try:
            self._build_signature()
        except SignatureUnreadable as exc:
            return str(exc)
        return ''

    def _build_signature(self) -> tuple[str, str, list]:
        """The signature (:meth:`_read_signature`), waiting for a file in use."""
        return read_patiently(self._read_signature, lambda: not self._running)

    def _read_signature(self) -> tuple[str, str, list]:
        """Render the profile signature for both body alternatives.

        Returns:
            ``(html_block, text_block, inline_images)`` — empty strings and an
            empty list when the profile has no ``signature.html``.

        Raises:
            SignatureUnreadable: There is one, but it cannot be read, or the
                profile was renamed or deleted since the run started.
        """
        # Use pdf_profile_name (human-readable dir name), not profile_name (UUID).
        sig_profile = self.pdf_profile_name or self.profile_name or 'default'
        builder = SignatureBuilder(sig_profile, snapshot_dir=self.snapshot_dir)
        sig_html, sig_images = builder.build(self._profile_data)
        sig_text = builder.build_text(self._profile_data)
        # After reading it: the name may belong to another profile by now.
        store = ProfileStore(get_app_data_dir() / "profiles")
        if not store.is_profile(sig_profile, self._profile_data.get('id')):
            raise SignatureUnreadable(
                sig_profile, "the profile was renamed or deleted, or profile.json is damaged")
        found = f"{len(sig_images)} image(s)" if sig_html else "none"
        logger.debug(f"Signature of profile '{sig_profile}': {found}")
        return sig_html, sig_text, sig_images

    def _build_mime(
        self,
        company: Dict,
        recipient_email: str,
        original_email: Optional[str],
        subject: str,
        email_body: str,
        pdf_paths: list[str],
        letter1_str: str,
        letter2_str: str,
    ) -> MIMEMultipart:
        """Assemble the RFC 2046 mixed/alternative MIME message with 0..2 PDF attachments.

        Args:
            pdf_paths: PDF letter paths to attach (may be empty for "no PDF").

        Returns:
            A fully assembled MIMEMultipart ready for mail_sender.send().
        """
        recipient_name = company.get('firma', '')

        # Message-ID doubles as the reply-matching key (IMAPWorker indexes it).
        tracking_id = email.utils.make_msgid(
            domain=self.smtp_config['from_email'].split('@')[-1]
        )
        # No reference line goes into the body. Replies are matched on
        # In-Reply-To, References and From+To+"Re:" (see IMAPWorker); the body
        # token was only the fourth fallback, and it reads as machine noise in
        # an otherwise personal letter.

        # The html alternative gets markdown_to_html; without the mirror call
        # here the plain one goes out with raw {br} / {blank:x} / ** tags.
        full_body_plain = markdown_to_text(email_body)
        sig_html, sig_text, sig_mime_parts = self._build_signature()

        if self.test_mode:
            full_body_plain = (
                f"\n🧪 TEST MODE ACTIVE\n"
                f"==========================================\n"
                f"Original recipient: {original_email}\n"
                f"Company: {recipient_name}\n"
                f"Letter dates: {letter1_str} / {letter2_str}\n"
                f"==========================================\n\n"
            ) + full_body_plain

        if sig_text:
            full_body_plain += f"\n\n{sig_text}"

        html_test_notice = ''
        if self.test_mode:
            html_test_notice = (
                f'<div style="background:#fff3cd;border:2px solid #ffc107;padding:10px;margin-bottom:20px;">'
                f'<strong>🧪 TEST MODE ACTIVE</strong><br>'
                f'Original recipient: {escape_html(original_email)}<br>'
                f'Company: {escape_html(recipient_name)}<br>'
                f'Letter dates: {escape_html(letter1_str)} / {escape_html(letter2_str)}'
                f'</div>'
            )
        # The invisible reply marker closes the body. A reply quotes it back,
        # and that token is what identifies the answer when the client dropped
        # In-Reply-To, the person wrote from a colleague's address or a ticket
        # system rewrote the subject (workers.reply_scanner).
        html_body = html_document(
            f'{html_test_notice}'
            f'<div style="white-space:pre-wrap;">{markdown_to_html(email_body)}</div>'
            f'{sig_html}'
            f'{hidden_ref_html(tracking_id)}'
        )

        body_node = build_body_node(full_body_plain, html_body, sig_mime_parts)

        # Only wrap the body in multipart/mixed when something is actually
        # attached — a mixed node with a single child is a needless layer, and
        # filters give a small bonus to a clean multipart/alternative.
        if pdf_paths or self.static_attachments:
            msg = MIMEMultipart('mixed')
            msg.attach(body_node)
        else:
            msg = body_node

        msg['From']       = email.utils.formataddr((
            self.smtp_config.get('from_name', '') or '',
            self.smtp_config['from_email']
        ))
        msg['To']         = recipient_email
        msg['Subject']    = subject
        msg['Message-ID'] = tracking_id
        # Amazon SES overwrites Message-ID with its own value but leaves
        # References alone, so our id is echoed back by a replying client
        # there too and ReplyIndex can still match the answer to this firm.
        # In-Reply-To is deliberately NOT set: on a first, cold contact that
        # claims to answer something the recipient never sent.
        msg['References'] = tracking_id
        msg[MAIL_ID_HEADER] = tracking_id
        # RFC 5322 requires Date. smtplib does not add it, and a missing Date
        # scores +1.4 in SpamAssassin (MISSING_DATE) besides leaving the mail
        # undated in the recipient's client.
        msg['Date']       = email.utils.formatdate(localtime=True)

        # Silent BCC — monitoring addresses receive a copy without appearing in To/CC.
        silent_bcc = normalize_bcc(self.smtp_config.get('silent_bcc'))
        if silent_bcc and company.get('_bcc_copy', True):
            msg['BCC'] = ', '.join(silent_bcc)
            logger.info(f"📬 Silent BCC: {', '.join(silent_bcc)}")

        for pdf_path in pdf_paths:
            with open(pdf_path, 'rb') as f:
                att = MIMEApplication(f.read(), _subtype='pdf')
                att.add_header('Content-Disposition', 'attachment', filename=os.path.basename(pdf_path))
                msg.attach(att)

        # Static per-firm attachments (any file type), same for every recipient.
        for att_path in self.static_attachments:
            self._attach_static_file(msg, att_path)

        return msg

    @staticmethod
    def _attach_static_file(msg: MIMEMultipart, path: str) -> None:
        """Attach an arbitrary file to *msg*, guessing its MIME type.

        Missing/unreadable files are logged and skipped so one bad attachment
        never aborts the send.
        """
        try:
            ctype, _ = mimetypes.guess_type(path)
            maintype, subtype = (ctype or 'application/octet-stream').split('/', 1)
            with open(path, 'rb') as f:
                part = MIMEBase(maintype, subtype)
                part.set_payload(f.read())
            encoders.encode_base64(part)
            part.add_header(
                'Content-Disposition', 'attachment',
                filename=os.path.basename(path),
            )
            msg.attach(part)
        except OSError as err:
            logger.warning(f"⚠️ Static attachment skipped ({path}): {err}")

    def _record_sent(self, company: Dict, outgoing: Optional[OutgoingEmail]) -> None:
        """Persist the record of a delivered email; never re-sends it.

        Runs after delivery has already succeeded, so it must not raise into
        the caller: a database fault here is a bookkeeping problem, and the
        one thing it may never cause is a second copy in the recipient's inbox.
        ``WorkerBase.record_delivery`` retries, reconnects and — as a last
        resort — journals the record.

        Args:
            company: The company that was mailed.
            outgoing: The message that was delivered. None is a bug (only a
                failed composition has none, and then nothing was sent); the
                send is still recorded, see :meth:`_outgoing_stand_in`.
        """
        if outgoing is None:
            outgoing = self._outgoing_stand_in(company)
        smtp_message_id = outgoing.msg.get('Message-ID')
        if not smtp_message_id:
            logger.warning("⚠️ Message-ID is NULL — followup threading will not work!")

        WorkerBase.record_delivery(
            self.db,
            lambda: self.db.sending.mark_email_sent(
                company_id=company['company_id'],
                recipient_email=outgoing.recipient_email,
                recipient_name=outgoing.recipient_name,
                status='sent_1',
                smtp_message_id=smtp_message_id,
                letter_date_1=outgoing.letter1_str,
                letter_date_2=outgoing.letter2_str,
                ki_text=company.get('ki_url_text'),
                pdf_count=outgoing.pdf_count,
                profile_name=self.profile_name,
                provider_message_id=outgoing.provider_message_id,
            ),
            journal_entry={
                'channel': 'email',
                'company_id': company.get('company_id'),
                'recipient_email': outgoing.recipient_email,
                'smtp_message_id': smtp_message_id,
                'provider_message_id': outgoing.provider_message_id,
                'profile_name': self.profile_name,
            },
        )

        status = "TEST_SUCCESS" if self.test_mode else "SUCCESS"
        self.log_sent_email(company, outgoing.recipient_email, status)

    def _outgoing_stand_in(self, company: Dict) -> OutgoingEmail:
        """What a delivered mail is recorded with when its outgoing copy is missing.

        Without its row the firm would be mailed again, so the send is recorded
        anyway: recipient, letter dates and PDF count come from the same sources
        :meth:`compose_email` uses; the message, and with it the Message-ID, is
        gone (followups for this firm will not thread).

        Args:
            company: The company that was mailed.

        Returns:
            An ``OutgoingEmail`` with an empty message.
        """
        logger.error(
            f"❌ Delivered to {company.get('firma', 'company')} "
            f"(ID: {company.get('company_id')}) without its outgoing message — "
            f"recorded without a Message-ID"
        )
        letter1_str, letter2_str = self._get_letter_date_strings()
        recipient_email = self.test_email if self.test_mode else company.get('email')
        return OutgoingEmail(
            msg=MIMEMultipart(),
            recipient_email=recipient_email or '',
            recipient_name=company.get('firma', ''),
            pdf_count=self._pdf_count(),
            letter1_str=letter1_str,
            letter2_str=letter2_str,
        )
    
    def log_sent_email(self, company: Dict, email_addr: str, status: str):
        """Append a one-line log entry to email_sent.txt with company, dates, and status."""
        timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

        letter1 = self.campaign_dates.get('letter_1_date')
        letter2 = self.campaign_dates.get('letter_2_date')
        letter1_str = letter1.strftime('%d.%m.%Y') if hasattr(letter1, 'strftime') else str(letter1)
        letter2_str = letter2.strftime('%d.%m.%Y') if hasattr(letter2, 'strftime') else str(letter2)

        log_line = (
            f"{timestamp} | ID:{company.get('company_id', '?')} | {email_addr} | "
            f"{company.get('firma', 'N/A')} | "
            f"Letters:{letter1_str}/{letter2_str} | {status}\n"
        )

        with open(get_app_data_dir() / "logs" / "email_sent.txt", 'a', encoding='utf-8') as f:
            f.write(log_line)
    
    def sleep_interruptible(self, seconds: int):
        """Sleep for the given duration, waking immediately on stop; blocking on pause.

        Uses threading.Event instead of polling so the thread does not busy-wait
        while paused and responds to stop() without waiting for the next tick.
        """
        end_time = time.time() + seconds
        while time.time() < end_time and self._running:
            if self._paused:
                # Blocked on pause — wakes immediately when resume() or stop() fires
                self._resume_event.wait()
                continue  # re-evaluate loop condition; don't count paused time toward delay
            remaining = min(1.0, end_time - time.time())
            if remaining > 0:
                # Short sleep for stop-check granularity; _resume_event not needed here
                # because stop() already sets _running = False which breaks the outer loop
                time.sleep(remaining)
    
    @property
    def is_paused(self) -> bool:
        """Public read-only view of the paused state for controllers."""
        return self._paused

    def get_stats(self) -> Dict[str, int]:
        """Return a consistent snapshot of sent/failed counts (thread-safe)."""
        with self._stats_lock:
            return {'sent_count': self.sent_count, 'failed_count': self.failed_count}

    def pause(self):
        """Set the paused flag; the run loop will block until resumed or stopped."""
        self._paused = True
        self._resume_event.clear()
        logger.info("⏸️ Campaign paused")
        self.status_changed.emit("Paused")

    def resume(self):
        """Clear the paused flag so the run loop continues processing."""
        self._paused = False
        self._resume_event.set()
        logger.info("▶️ Campaign resumed")
        self.status_changed.emit("Running")

    def stop(self):
        """Set the running flag to False; the run loop exits at the next check point.

        Also sets _resume_event so any pause-wait unblocks immediately instead of
        waiting for the next poll cycle.
        """
        self._running = False
        self._stop_requested = True
        self._resume_event.set()  # unblock any pause-wait so the thread can exit
        logger.info("⏹️ Campaign stopped")
        self.status_changed.emit("Stopped")
    
    def _ki_text(self, company: Dict, company_name: str) -> str:
        """Generate the firm's AI paragraph into ``company['ki_url_text']``.

        When no AI entry can answer (all out, or ten minutes of only limits
        or outages), or the AI failed the third firm in a row, the campaign
        pauses and the same firm is generated again after Resume, like
        :meth:`_deliver`: nothing went out, so there is no failed row and the
        firm stays in the list. A refused text is left out of the mail
        (:meth:`_go_without_the_text`). Any other failure goes through the three-days
        rule (:meth:`_ki_text_failed`).

        Returns:
            ``"ok"`` to send the mail, ``"left"`` when the firm stays sendable
            for another day, ``"failed"`` when it was recorded as failed,
            ``"stopped"`` when the run was stopped.
        """
        urls = self._collect_urls(company)
        if not urls:
            logger.warning(f"⚠️ No URLs for {company_name}, sending without AI")
            return "ok"
        self._ki_company = company_name
        service = self.gemini_service
        assert service is not None, "_ki_text runs only with a GeminiService (see run)"
        while True:
            try:
                ki_text = service.generate_personalization(
                    urls, company_name,
                    on_retry=self._on_llm_event,
                    is_stopped=lambda: not self._running,
                    language=self._get_ki_language(),
                    is_paused=lambda: self._paused,
                )
            except Exception as e:
                if isinstance(e, LLMError) and e.kind is ErrorKind.STOPPED:
                    self.status_changed.emit(tr(K.campaign.ai_stopped_in_wait))
                    return "stopped"
                if not self._running:
                    return "stopped"
                outcome = self._pause_or_count(company, company_name, e)
                if outcome is not None:
                    return outcome
                self._resume_event.wait()  # blocks until resume() or stop()
                if not self._running:
                    return "stopped"
                self._refresh_the_ai()
                continue  # the same firm again
            self._ai_failures.note(written=True, ai_failed=False)
            self._ki_text_done(company, company_name, ki_text)
            return "ok"

    def _pause_or_count(self, company: Dict, company_name: str, exc: Exception) -> Optional[str]:
        """Pause the run for a failed letter text, count the firm's failed day, or go without.

        A pause never counts a day: no AI entry can answer, or the AI failed
        the third firm in a row (``AIFailuresInARow``), which holds this firm.
        The held firm goes through the three-days rule when the AI fails it
        again on its content after Resume; after an outage the run pauses
        again. A text the content check refused is no failure of the firm or
        the AI: the mail goes out without it. Every other failure, the
        website's included, counts a day.

        Returns:
            None when the run was paused and the firm stays in the list,
            ``"ok"`` to send the mail without a text, else what
            :meth:`_ki_text_failed` did with the firm (``"left"``, ``"failed"``).
        """
        if isinstance(exc, TextRefusedError):
            self._go_without_the_text(company, company_name, exc)
            return "ok"
        if self._no_ai_entry_now(exc):
            self._pause_for_the_ai(exc)
            return None
        reason = ai_failure_reason(exc)
        pause = self._ai_failures.note(written=False, ai_failed=reason is not None,
                                       content=is_content_failure(exc))
        if pause and reason is not None:  # note() pauses only on an AI failure
            count = AIFailuresInARow.LIMIT
            logger.error(f"❌ Pausing the campaign — the AI failed {count} firms in a row: "
                         f"{getattr(exc, 'db_message', exc)}")
            self.pause()
            self.status_changed.emit(tr(K.campaign.paused_ai_failures_in_a_row,
                                        count=count, reason=tr(reason)))
            return None
        return self._ki_text_failed(company, company_name, exc)

    def _go_without_the_text(self, company: Dict, company_name: str,
                             exc: TextRefusedError) -> None:
        """Say that the firm's mail goes out without an AI text, like one without a website.

        Nothing of the refused text is kept: ``company`` gets no
        ``ki_url_text``, so neither the mail, the letters, the contact form nor
        the sent row hold it.
        """
        self._ai_failures.note(written=True, ai_failed=False)  # the AI did answer
        self._end_rate_limit()
        self.gemini_stats['skipped'] += 1
        logger.warning(f"⚠️ {company_name} (ID: {company.get('company_id')}): AI text refused "
                       f"({exc.kind}), sending without AI")
        self.status_changed.emit(tr(K.campaign.ki_text_refused, company=company_name))

    def _refresh_the_ai(self) -> None:
        """After Resume from an AI pause: take the saved AI settings, try rejected entries again.

        A key or model fixed in the settings during the pause is used for the
        same firm; an entry skipped until restart (rejected key, missing
        model) is asked once more. A daily quota and the cooldowns stay.
        """
        if self._llm is None:
            return
        make_llm(self.config.settings)
        self._llm.entries.reprobe()

    @staticmethod
    def _no_ai_entry_now(exc: Exception) -> TypeGuard[LLMError]:
        """True when no AI entry can answer now or the privacy filter is out: not this firm's failure."""
        return isinstance(exc, AllEntriesOut) or (
            isinstance(exc, LLMError)
            and exc.kind in (ErrorKind.STALLED, ErrorKind.PRIVACY_GATE))

    def _ki_text_done(self, company: Dict, company_name: str, ki_text: Optional[str]) -> None:
        """Put the paragraph into the firm's data and end a rate-limit wait."""
        self._end_rate_limit()
        if ki_text:
            company['ki_url_text'] = ki_text
            self.gemini_stats['generated'] += 1
        else:
            logger.warning(f"⚠️ Empty AI response for {company_name}, continuing without AI")
            self.gemini_stats['skipped'] += 1

    def _end_rate_limit(self) -> None:
        """End the dashboard's rate-limit countdown once an answer arrived."""
        if self._rate_limited:
            self._rate_limited = False
            self.rate_limit_ended.emit()

    def _ki_text_failed(self, company: Dict, company_name: str, exc: Exception) -> str:
        """Count the day of a failed paragraph; file the firm on its third distinct day.

        Website, answer and request failures count alike. Before
        the third day the firm is left like ``LEFT_SENDABLE``: no failed row,
        no ``email_failed``, so it stays reserved for Reschedule.
        Filed on the third day, its days are cleared.

        Returns:
            ``"left"`` when the firm stays sendable, ``"failed"`` when it was filed.
        """
        # Structured "STATUS (code): detail" set by GeminiService or the
        # LLMError's "KIND (code): detail": kept with the day.
        db_msg = getattr(exc, 'db_message', str(exc))
        self.gemini_stats['failed'] += 1
        reason = tr(ki_text_reason(exc))
        days = self._count_ki_text_day(company, db_msg)
        if days is None or days < KI_TEXT_DAYS:
            with self._stats_lock:
                self.ai_left_count += 1
            if days is None:  # the day count is unknown: the line names no day
                self.status_changed.emit(tr(K.campaign.ki_text_left_no_day,
                                            company=company_name, reason=reason))
                return "left"
            logger.warning(f"⏭️ {company_name}: no AI text ({db_msg}), day {days} of "
                           f"{KI_TEXT_DAYS}, left sendable")
            self.status_changed.emit(tr(K.campaign.ki_text_left, company=company_name,
                                        reason=reason, n=days))
            return "left"
        with self._stats_lock:
            self.failed_count += 1
        if isinstance(exc, LLMError) and exc.kind is ErrorKind.REFUSED:
            # The refusal names the provider (the other one, if asked, too).
            reason = tr(K.campaign.ai_refused_db, provider=provider_name(exc.provider))
        self.status_changed.emit(tr(K.campaign.ki_text_skipped_three_days,
                                    company=company_name, reason=reason))
        logger.warning(f"{company_name}: no AI text on {days} days, filed failed ({db_msg})")
        filed = self._save_failed(company, tr(K.campaign.ki_text_failed_three_days, reason=reason))
        if filed:  # released by the user later, the firm starts again from day 1
            self._forget_ki_text_days(company)
        return "failed"

    def _count_ki_text_day(self, company: Dict, db_msg: str) -> Optional[int]:
        """Record today as a failed AI-text day of the firm; on how many days it failed.

        Test Mode records nothing and every failure is its first day.

        Returns:
            The distinct days, or None when the write failed: the firm is then
            left for another day rather than filed, and the error is logged.
        """
        if self.test_mode:
            return 1
        try:
            return self.db.sending.record_ki_text_failure(
                self.profile_name, company['company_id'], self._today(), db_msg)
        except Exception as exc:  # the database is down: never file the firm for it
            logger.error(f"❌ Could not record the failed AI-text day of "
                         f"{company.get('firma', 'company')}: {exc}", exc_info=True)
            return None

    def _forget_ki_text_days(self, company: Dict) -> None:
        """After a sent mail or filing it failed: forget the firm's AI-text days (not in Test Mode)."""
        if self.test_mode:
            return
        try:
            self.db.sending.clear_ki_text_failures(self.profile_name, company['company_id'])
        except Exception as exc:  # bookkeeping only: the firm is mailed or filed, go on
            logger.warning(f"Could not clear the failed AI-text days of "
                           f"{company.get('firma', 'company')}: {exc}")

    def _pause_for_the_ai(self, exc: LLMError) -> None:
        """Pause the run because no AI entry can answer, and say why and until when.

        Args:
            exc: ``AllEntriesOut``, a ``STALLED`` error, or ``PRIVACY_GATE``:
                the privacy filter is on and cannot load its model, so
                nothing is sent.
        """
        if exc.kind is ErrorKind.PRIVACY_GATE:
            self.status_changed.emit(tr(K.campaign.privacy_filter_unavailable, model=pii.MODEL))
            text = tr(K.campaign.paused_privacy_filter)
        elif isinstance(exc, AllEntriesOut) and exc.earliest_reset is not None:
            at = datetime.fromtimestamp(exc.earliest_reset).strftime('%H:%M')
            text = tr(K.campaign.paused_ai_entries_out, time=at)
        elif isinstance(exc, AllEntriesOut):
            text = tr(K.campaign.paused_ai_entries_out_no_time)
        elif exc.cause in RATE_KINDS:
            text = tr(K.campaign.paused_ai_limits_10_min)
        else:
            text = tr(K.campaign.paused_ai_outage_10_min)
        logger.error(f"❌ Pausing the campaign, no AI entry can answer: {exc.db_message}")
        self.pause()
        self.status_changed.emit(text)

    def _on_llm_event(self, event: LLMEvent) -> None:
        """Show the LLM client's failovers and waits in the status line.

        A wait for the per-minute limit also starts the dashboard's rate-limit
        countdown; every wait counts toward today's AI waiting time.
        """
        if event.kind == "wait":
            seconds = int(round(event.seconds))
            if event.reason == "rate":
                self._rate_limited = True
                self.rate_limit_started.emit(seconds)
            self._count_ai_wait(seconds)
        self.status_changed.emit(event_text(event, company=self._ki_company))

    def _count_ai_wait(self, seconds: int) -> None:
        """Add a wait to today's AI waiting time (dashboard)."""
        try:
            self.db.stats.increment_stat_today("gemini_wait_seconds", seconds)
        except Exception as exc:  # a statistic must never end the campaign
            logger.warning(f"Could not count {seconds}s of AI waiting: {exc}")

    def _collect_urls(self, company: dict) -> list:
        """Return a list containing the company's main website URL, if available."""
        urls = []
        if company.get('website'):
            urls.append(company['website'])
        # Not using about_url or services_url - main website only for better reliability
        return urls

