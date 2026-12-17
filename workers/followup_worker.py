#!/usr/bin/env python3
"""
FollowupSendWorker — QThread that sends threaded followup (email_2) emails.

Responsibilities:
  - Check the mailbox for replies to the selected emails first
    (workers.reply_scanner) and refuse to send when that check fails
  - Iterate over companies ready for followup (status='sent_1', N days passed),
    re-reading each row's status right before its email
  - Build email_2 with proper In-Reply-To / References headers for threading
  - Reconstruct email_1 quote block (HTML + plain)
  - Re-generate PDF attachments from stored ki_text
  - Write result to DB via db.sending.mark_followup_sent()
  - Emit progress / result signals for the UI

Does NOT generate AI text (uses stored ki_text from DB).
Uses shared.mail_sender, which picks SMTP or Amazon SES per the app-wide
setting, for the actual delivery.
"""

import email.utils
import logging
import os
import time
from datetime import datetime
from email.mime.application import MIMEApplication
from email.mime.multipart import MIMEMultipart
from typing import Dict, List, Optional

from PyQt6.QtCore import QThread, pyqtSignal

from shared.campaign_run_config import DEFAULT_EMAIL_SUBJECT
from shared import mail_sender
from shared.email_leads import first_address
from shared.delivery_outcome import NotTakenInARow, UnknownOutcomes
from shared.person_name import gendered_salutation, is_usable_person_name
from shared.smtp_sender import (
    bcc_copy_due,
    build_body_node,
    escape_html,
    html_document,
    markdown_to_html,
    markdown_to_text,
    normalize_bcc,
)
from workers.followup_email_builder import (
    build_quote_html,
    build_quote_plain,
    deliver,
    generate_followup_pdfs,
    pdf_context,
    read_profile_files,
    sending_allowed,
    should_reproduce_email1,
    send_counted,
)
from workers.letter_diagnostics import LetterDefect
from workers.pdf_generator import discard_generated_pdfs
from workers.reply_check import ReplyCheck
from workers.reply_scanner import MAIL_ID_HEADER, ReplyCheckError, hidden_ref_html
from workers.template_engine import TemplateEngine
from workers.worker_base import WorkerBase

logger = logging.getLogger(__name__)


class FollowupSendWorker(QThread):
    """
    Background worker: send followup (email_2) emails.

    Signals:
        progress(current, total)  — after each company
        company_done(index, success, name)
                                  — per company result for table update
        company_skipped(index, name)
                                  — company answered meanwhile; no followup sent
        check_failed(str)         — reply check failed; nothing was sent
        status_update(str)        — human-readable status line
        finished_stats(sent, failed) — campaign totals. Named ``finished_stats``
            (not ``finished``) so the built-in ``QThread.finished`` stays
            available for safe disposal.
    """

    progress      = pyqtSignal(int, int)
    company_done  = pyqtSignal(int, bool, str)   # (row_index, success, company_name)
    company_skipped = pyqtSignal(int, str)       # (row_index, company_name)
    check_failed  = pyqtSignal(str)              # reply check error — nothing sent
    status_update = pyqtSignal(str)
    finished_stats = pyqtSignal(int, int)         # (sent, failed)
    # Campaign-manager signals
    delay_started = pyqtSignal(int)               # seconds until next followup email

    def __init__(
        self,
        companies: List[Dict],
        smtp_config: dict,
        campaign_settings: dict,
        config,
        db_manager,
        pdf_dir: str,
        profile_name: Optional[str] = None,
        reply_groups=None,
    ):
        """
        Args:
            companies:         rows from db.followups.get_companies_for_followup()
            smtp_config:       dict with smtp_host/port/user/password/from_email/from_name
            campaign_settings: dict with delay_between_emails, email_subject, etc.;
                               the booking link comes from the profile instead
            config:            the app's ConfigManager. Test Mode is read once, for
                               this run
            db_manager:        The connected ``Database``
            pdf_dir:           directory for generated PDFs
            profile_name:      active profile UUID for per-profile DB tables
            reply_groups:      Callable returning the mailbox groups the
                               pre-send check must cover, supplied by MainWindow
                               via the tab. Not re-derived here: this worker's
                               own profile loader reads the ACTIVE profile name
                               from the app config while ``profile_name`` is
                               a UUID, so re-deriving could read one firm's
                               mailbox while writing another firm's rows.

        Raises:
            ProfileUnreadable: The mails would go out without their signature.
        """
        super().__init__()

        self.companies        = companies
        self.reply_groups     = reply_groups or (lambda: [])
        self.smtp_config      = smtp_config
        self.config           = config
        self.db               = db_manager   # swapped for a dedicated connection in run()
        self._shared_db       = db_manager
        self.pdf_dir          = pdf_dir
        self.profile_name     = profile_name

        self.test_mode  = config.settings.test_mode.enabled
        self.test_email = config.settings.test_mode.test_email.strip()

        # Capture the active profile name at construction time so that template
        # lookups always use the correct profile even if the user switches profiles
        # while this worker is running.
        # No active profile means 'default', as everywhere in the app.
        self._template_profile: str = config.settings.active_profile or 'default'

        self._running = True
        self._paused  = False
        #: True when the run ended early because the follow-up brake was set.
        self.stopped_by_brake = False
        #: Why no more mails could be sent, when that ended the run early.
        self.stopped_because = ""

        # Profile data for signature rendering — loaded once at construction time
        self._profile_data: dict = self._load_profile_data()

        # The firm's own booking link, fixed for the whole run. An empty one is an
        # answer: the global config holds the link of whichever profile is active.
        firm = self._profile_data.get('campaign', {})
        self.settings = {**campaign_settings, 'terminlink': firm.get('terminlink') or ''}

    # =========================================================================
    # PROFILE DATA
    # =========================================================================

    def _load_profile_data(self) -> dict:
        """Load profile data for signature rendering (raises ProfileUnreadable).

        ``smtp_config`` comes from the app config, which holds a default where
        profile.json is damaged. A campaign cannot send with such a login, so
        this run must not either.
        """
        from shared.profile_manager import ProfileManager, ProfileUnreadable
        from workers.template_loader import TemplateLoader

        profiles = ProfileManager(self.config, TemplateLoader())
        profile = profiles.load_profile_for_sending(self._template_profile)
        if profiles.has_damaged_login(profile, mail_sender.backend_of(self.smtp_config)):
            raise ProfileUnreadable(self._template_profile)
        return profile

    # =========================================================================
    # MAIN LOOP
    # =========================================================================

    def run(self):
        sent   = 0
        failed = 0
        total  = len(self.companies)
        delay  = int(self.settings.get('delay_between_emails', 120))
        own_db = None
        unknown, not_taken = UnknownOutcomes(), NotTakenInARow()

        logger.info(f"🚀 FollowupSendWorker started — {total} companies, delay={delay}s")
        self.status_update.emit(f"Starting followup campaign: {total} emails…")

        try:
            # Dedicated DB connection — this worker writes from its own thread.
            self.db, own_db = WorkerBase.open_dedicated_db(self._shared_db)

            # The table may have been loaded long before, with or without a
            # "Check replies" click — look again, for exactly these emails.
            # A check that cannot complete sends nothing.
            try:
                self._check_replies()
            except Exception as exc:  # ReplyCheckError, or the DB read failing
                if not isinstance(exc, ReplyCheckError):
                    logger.error("Reply check crashed", exc_info=True)
                logger.error(f"❌ Followup aborted, reply check failed: {exc}")
                self.status_update.emit(f"❌ Reply check failed — nothing sent: {exc}")
                self.check_failed.emit(str(exc))
                return

            for i, company in enumerate(self.companies):
                # Honour pause: block until resumed or stopped
                self._check_brake()
                while self._paused and self._running:
                    time.sleep(1)
                    self._check_brake()
                if not self._running:
                    break

                name = company.get('company_name', 'Unknown')
                try:
                    status = self.db.sending.get_email_status(
                        company.get('email_sent_id'), profile_name=self.profile_name
                    )
                except Exception as exc:
                    # Unsure whether it was answered → do not send.
                    logger.error(f"❌ [{i + 1}/{total}] {name}: status unreadable ({exc}) — skipped")
                    failed += 1
                    self.company_done.emit(i, False, name)
                    self.progress.emit(i + 1, total)
                    continue
                if status != 'sent_1':
                    logger.info(
                        f"⏭️ [{i + 1}/{total}] {name}: status is {status!r}, not sent_1 "
                        f"— replied or changed meanwhile, no followup"
                    )
                    self.company_skipped.emit(i, name)
                    self.progress.emit(i + 1, total)
                    continue

                self.status_update.emit(f"Sending to {name}… ({i + 1}/{total})")

                company['_bcc_copy'] = bcc_copy_due(i, total)
                outcome, text = send_counted(
                    lambda: self._send_followup(company),
                    lambda: not self._running, unknown, not_taken, i == total - 1)
                if outcome == "stopped":  # nothing went out: it stays at sent_1
                    logger.info(f"⏹️ [{i + 1}/{total}] Stopped before the followup to {name}")
                    break
                sent += outcome == "sent"
                failed += outcome != "sent"
                self.company_done.emit(i, outcome == "sent", name)
                if outcome == "sent":
                    logger.info(f"✅ [{i + 1}/{total}] Followup sent to {name}")
                else:
                    logger.error(f"❌ [{i + 1}/{total}] Followup not sent to {name}: {text}")
                if outcome in ("stop", "outage"):  # the rest stays at sent_1
                    self.stopped_because = text
                    self.status_update.emit(f"⚠️ Sending stopped: {text}")
                    break

                self.progress.emit(i + 1, total)

                # Interruptible delay (skip after last email)
                if i < total - 1 and self._running and delay > 0:
                    self.status_update.emit(f"Next followup in {delay}s…")
                    self.delay_started.emit(delay)
                    self._sleep(delay)
        finally:
            if own_db is not None:
                own_db.disconnect()
            self.db = self._shared_db
            self.status_update.emit(
                f"✅ Followup complete — sent: {sent}, failed: {failed}"
            )
            logger.info(f"FollowupSendWorker finished — sent={sent}, failed={failed}")
            self.finished_stats.emit(sent, failed)

    # =========================================================================
    # REPLY CHECK
    # =========================================================================

    def _check_replies(self) -> None:
        """Mark the selected emails the recipients already answered.

        Raises:
            ReplyCheckError: The mailbox could not be checked.
        """
        selected = {c.get('email_sent_id') for c in self.companies}
        groups = self.reply_groups()
        if not groups:
            # The gate before this worker refuses without a mailbox; this is the
            # belt to those braces. A caller that skipped the gate must still
            # send nothing rather than proceed unchecked.
            raise ReplyCheckError(
                "reply mailbox not set up: IMAP server, user or password missing"
            )
        self.status_update.emit("Checking the mailbox for replies…")

        # The scan covers the whole MAILBOX, not just the selected rows and not
        # just this profile. A reply threads to one Message-ID, and if that row
        # happens not to be selected the answer would be unrecognisable while
        # the firm's selected row still got its followup. The wider scope is
        # also what makes advancing the watermark safe - see workers.reply_check.
        answered: list = []
        report = ReplyCheck(self.db).run(
            groups,
            is_stopped=lambda: not self._running,
            on_error="raise",
            on_recorded=answered.append,
        )
        answered_here = [r for r in answered if r.get('id') in selected]
        logger.info(
            f"Pre-send reply check: {report.recorded} answered email(s) found "
            f"({len(answered_here)} of the {len(selected)} selected) — those get no followup"
        )
        if report.marks_withheld:
            logger.info(f"Reply check: {'; '.join(report.marks_withheld)}")

    # =========================================================================
    # FOLLOWUP EMAIL BUILDER
    # =========================================================================

    def _send_followup(self, company_data: Dict):
        """Build and send one threaded followup email."""
        original_message_id = company_data.get('smtp_message_id', '')

        if not original_message_id:
            raise ValueError("Missing smtp_message_id — cannot thread followup")

        # Normalise Message-ID format (should start/end with < >)
        if not original_message_id.startswith('<'):
            original_message_id = '<' + original_message_id
        if not original_message_id.endswith('>'):
            original_message_id = original_message_id + '>'

        # Recipient. Test Mode without a test address refuses — it must never
        # fall through to the real recipient (email_1 refuses the same way).
        # One address, also for a first mail recorded with a list of them.
        firm_email = first_address(company_data.get('email'))
        recipient_email = firm_email
        if self.test_mode:
            if not self.test_email:
                raise ValueError("Test Mode is on but no test email address is set")
            recipient_email = self.test_email
        if not recipient_email:
            raise ValueError("No recipient email")

        recipient_name = company_data.get('company_name', 'Unknown')

        # Normalise sent_at
        sent_at = company_data.get('sent_at')
        if sent_at and isinstance(sent_at, str):
            try:
                sent_at = datetime.fromisoformat(sent_at)
            except Exception:
                sent_at = None

        # Dates stored in DB
        datum_schreiben_1 = company_data.get('letter_date_1', '')
        datum_schreiben_2 = company_data.get('letter_date_2', '')

        if sent_at and hasattr(sent_at, 'strftime'):
            datum_email_1   = sent_at.strftime('%d.%m.%Y')
            uhrzeit_email_1 = sent_at.strftime('%H:%M')
        else:
            datum_email_1   = datetime.now().strftime('%d.%m.%Y')
            uhrzeit_email_1 = datetime.now().strftime('%H:%M')

        # Build salutation fields
        ceo_name      = company_data.get('ceo_name', '') or ''
        ceo_gender    = (company_data.get('ceo_gender') or '').strip()
        ceo_last_name = ceo_name.split()[-1] if ceo_name and ' ' in ceo_name else ceo_name
        # Judged on the full name: a surname that reads like a salutation
        # ("Volkmar Herr") is still a surname.
        if not is_usable_person_name(ceo_name):
            ceo_last_name = ''

        # An unknown gender is addressed neutrally, never as "Herr": the
        # follow-up quotes a mail whose body was rendered by ContentGenerator,
        # which is neutral in that case, so guessing here would also make the
        # two disagree. Companies without a gender are the norm in the
        # e-mail-only lead mode.
        anrede_title = gendered_salutation(ceo_gender)
        if ceo_last_name and anrede_title and ceo_name != 'Damen und Herren':
            anrede_short  = f"{ceo_gender} {ceo_last_name}"
            anrede_line   = f"{anrede_title} {ceo_last_name},"
        else:
            anrede_short = "Damen und Herren"
            anrede_title = 'Sehr geehrte'
            anrede_line  = "Sehr geehrte Damen und Herren,"

        company_data['anrede_line']  = anrede_line
        company_data['anrede_short'] = anrede_short

        # This may wait for a file in use; Stop and the brake end the wait.
        loader, sig_html, sig_mime_parts, sig_text = read_profile_files(
            self._template_profile, self._profile_data, self._is_stopped
        )

        # Render email_2 template
        email_2_tmpl   = loader.get_template('email_2')
        engine         = TemplateEngine()

        context = {
            'anrede_short':     anrede_short,
            'anrede_line':      anrede_line,
            'anrede_title':     anrede_title,
            'datum_schreiben_1': datum_schreiben_1,
            'datum_schreiben_2': datum_schreiben_2,
            'datum_email_1':    datum_email_1,
            'uhrzeit_email_1':  uhrzeit_email_1,
            'terminlink':       self.settings['terminlink'],
            **pdf_context(company_data),
        }

        email_body = engine.render(email_2_tmpl, context)

        # Build MIME message
        # An empty profile subject means "default" — exactly what email_1
        # resolved it to (build_campaign_run_config). A bare "Re: " would not
        # even thread with the first email.
        original_subject = self.settings.get('email_subject') or DEFAULT_EMAIL_SUBJECT
        subject = f"Re: {original_subject}"

        msg = MIMEMultipart('mixed')
        msg['From']       = email.utils.formataddr((
            self.smtp_config.get('from_name', '') or '',
            self.smtp_config['from_email']
        ))
        msg['To']         = recipient_email
        msg['Subject']    = subject
        new_message_id = email.utils.make_msgid(
            domain=self.smtp_config['from_email'].split('@')[-1]
        )
        msg['Message-ID'] = new_message_id
        # RFC 5322 requires Date; smtplib does not add it (SpamAssassin
        # MISSING_DATE = +1.4).
        msg['Date']       = email.utils.formatdate(localtime=True)
        msg['In-Reply-To'] = original_message_id
        msg['References']  = original_message_id
        msg[MAIL_ID_HEADER] = new_message_id

        # Silent BCC — monitoring copy, invisible to the recipient.
        silent_bcc = normalize_bcc(self.smtp_config.get('silent_bcc'))
        if silent_bcc and company_data.get('_bcc_copy', True):
            msg['BCC'] = ', '.join(silent_bcc)
            logger.info(f"📬 Silent BCC (followup): {', '.join(silent_bcc)}")

        # Build quote blocks (HTML + plain) — regenerated original email_1.
        # Reproduce when email_1 was static, or when its AI text is available;
        # skip only when email_1 needed AI text that wasn't stored.
        reproduce_email1 = should_reproduce_email1(company_data, loader)
        quote_html  = ''
        quote_plain = ''
        if reproduce_email1:
            try:
                quote_html = build_quote_html(
                    company_data, sent_at, self.smtp_config, self.settings,
                    self.config, loader, sig_html,
                )
                quote_plain = build_quote_plain(
                    company_data, sent_at, self.smtp_config, self.settings,
                    self.config, loader,
                )
                logger.info(
                    f"email_1 quote rebuilt for {recipient_name} "
                    f"({len(quote_html)} chars HTML, {len(quote_plain)} chars plain)"
                )
            except Exception as e:
                logger.warning(
                    f"Could not build quote block for {recipient_name}: {e}",
                    exc_info=True,
                )
        else:
            logger.info(
                f"email_1 quote skipped for {recipient_name}: email_1 uses "
                f"{{ki_url_text}} but no usable ki_text was stored"
            )

        # Test-mode notice
        html_test_notice = ''
        if self.test_mode:
            html_test_notice = (
                f'<div style="background:#fff3cd;border:2px solid #ffc107;padding:10px;margin-bottom:20px;">'
                f'<strong>🧪 TEST MODE — FOLLOWUP</strong><br>'
                f'Company: {escape_html(recipient_name)}<br>'
                f'Original sent: {escape_html(datum_email_1)} at '
                f'{escape_html(uhrzeit_email_1)}<br>'
                f'Threading to: {escape_html(original_message_id[:50])}…'
                f'</div>'
            )

        # Invisible reply marker, carrying this mail's token AND the first
        # mail's: an answer to either one is then identifiable from the body
        # alone (workers.reply_scanner).
        ref_marker = hidden_ref_html(new_message_id, original_message_id)
        html_email = html_document(
            f'<div dir="ltr">'
            f'{html_test_notice}'
            f'{markdown_to_html(email_body)}'
            f'{sig_html}'
            f'</div>'
            f'{quote_html}'
            f'{ref_marker}'
        )
        # Signature sits between body and quote in both alternatives so the
        # plain part is not left without the sender's contact block.
        plain_text = (
            markdown_to_text(email_body)
            + (f"\n\n{sig_text}" if sig_text else '')
            + quote_plain
        )

        msg.attach(build_body_node(plain_text, html_email, sig_mime_parts))

        # PDF attachments (re-generated from templates + stored ki_text) —
        # same reproduce decision as the email_1 quote above.
        if reproduce_email1:
            try:
                pdf_paths = generate_followup_pdfs(
                    company_data, self.pdf_dir, self.settings,
                    self.config, loader,
                )
                try:
                    for pdf_path in pdf_paths:
                        with open(pdf_path, 'rb') as f:
                            part = MIMEApplication(f.read(), _subtype='pdf')
                            part.add_header(
                                'Content-Disposition', 'attachment',
                                filename=os.path.basename(pdf_path)
                            )
                            msg.attach(part)
                finally:
                    discard_generated_pdfs(pdf_paths)
                logger.info(f"   Attached {len(pdf_paths)} PDF(s) to followup")
            except LetterDefect:
                # The followup exists to re-attach the original letters. If they
                # cannot be produced correctly, sending the mail without them is
                # a silent downgrade of exactly the kind this refusal exists to
                # stop — the caller counts it as "not sent" and logs the reason.
                raise
            except Exception as e:
                logger.warning(f"   PDF generation failed for {recipient_name}: {e}")

        # Send
        logger.info(f"🔗 Followup threading: In-Reply-To={original_message_id[:40]}…")
        unknown = deliver(self.smtp_config, msg, is_stopped=self._is_stopped,
                          is_paused=lambda: self._paused)

        # Test Mode: the firm itself got no followup, so its row stays open.
        if recipient_email.lower() == firm_email.lower():
            # Record in DB. The followup is already delivered, so a failing write
            # must not raise: the caller counts an exception as "not sent", which
            # would leave the company at status sent_1 and queue it for a second
            # followup on the next refresh.
            WorkerBase.record_delivery(
                self.db,
                lambda: self.db.sending.mark_followup_sent(
                    company_id=company_data['company_id'],
                    recipient_email=recipient_email,
                    recipient_name=recipient_name,
                    smtp_message_id=new_message_id,
                    original_message_id=original_message_id,
                    letter_date_1=datum_schreiben_1,
                    letter_date_2=datum_schreiben_2,
                    status='sent_2',
                    profile_name=self.profile_name,
                    email_sent_id=company_data.get('email_sent_id'),
                    error_message=str(unknown) if unknown else None,
                ),
                journal_entry={
                    'channel': 'followup',
                    'company_id': company_data.get('company_id'),
                    'recipient_email': recipient_email,
                    'smtp_message_id': new_message_id,
                    'profile_name': self.profile_name,
                },
            )
        if unknown:
            raise unknown

    # =========================================================================
    # FLOW CONTROL
    # =========================================================================

    def _sleep(self, seconds: int):
        """Interruptible sleep — checks stop and pause flags every second."""
        for _ in range(seconds):
            self._check_brake()
            if not self._running:
                return
            while self._paused and self._running:
                time.sleep(1)
                self._check_brake()
            time.sleep(1)

    def _is_stopped(self) -> bool:
        """True once the run was stopped, also by the brake."""
        self._check_brake()
        return not self._running

    def _check_brake(self) -> None:
        """Stop the run when follow-up sending was switched off.

        Only called before a mail is built: the one being sent finishes, and the
        rest stay at sent_1, so a later run sends them.
        """
        if self._running and not sending_allowed(self.config):
            self.stopped_by_brake = True
            logger.warning("Follow-up run stopped: follow-up sending was switched off")
            self.stop()

    def pause(self):
        """Set the paused flag; the run loop blocks until resumed or stopped."""
        self._paused = True
        logger.info("⏸️ FollowupSendWorker paused")
        self.status_update.emit("Paused")

    def resume(self):
        """Clear the paused flag so the run loop continues."""
        self._paused = False
        logger.info("▶️ FollowupSendWorker resumed")
        self.status_update.emit("Running")

    def stop(self):
        """Set the running flag to False; the run loop exits at the next checkpoint."""
        self._running = False
        self._paused  = False  # Unblock any pending pause so thread can exit
        logger.info("⏹️ FollowupSendWorker stopped")
        self.status_update.emit("Stopped")
