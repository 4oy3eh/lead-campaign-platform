"""FollowupScheduledWorker — auto-execute a scheduled followup.

Execution phases (all in one QThread):
    1. Load company_ids that were actually sent (status='sent' in
       scheduled_campaign_companies for this campaign).
    2. IMAP check (workers.reply_scanner): scan the mailbox for replies to
       those emails only, mark replied ones as 'in_process' in emails_sent.
       A check that cannot complete aborts the run — nothing is sent, the
       followup is marked failed and can be rescheduled.
    3. Load companies still at status='sent_1' from emails_sent (not yet replied).
    4. Send followup emails via FollowupSendWorker logic (reused inline),
       re-checking each row is still at sent_1 right before its email.

Signals emitted to MainWindow/ScheduledCampaignsTab:
    log(str)                      — human-readable status line
    phase_changed(str)            — 'imap' | 'sending' | 'done'
    progress(current, total)      — during send phase
    finished_stats(followup_id, sent, failed)
    error(followup_id, message)
"""

from __future__ import annotations

import email.utils
import json
import logging
import os
import threading
import time
from datetime import datetime
from email.mime.application import MIMEApplication
from email.mime.multipart import MIMEMultipart

from PyQt6.QtCore import QThread, pyqtSignal

from shared.campaign_run_config import DEFAULT_EMAIL_SUBJECT
from shared.delivery_outcome import NotTakenInARow, UnknownOutcomes
from shared.email_leads import first_address
from shared.person_name import gendered_salutation, is_usable_person_name
from shared.smtp_sender import (
    bcc_copy_due,
    build_body_node,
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
from workers.reply_check_worker import groups_for_profile
from workers.reply_scanner import MAIL_ID_HEADER, ReplyCheckError, hidden_ref_html
from workers.template_engine import TemplateEngine
from workers.worker_base import WorkerBase

logger = logging.getLogger(__name__)


class FollowupScheduledWorker(QThread):
    """QThread that executes one scheduled followup end-to-end.

    Args:
        followup_id:    ID in scheduled_followups table.
        campaign_id:    Parent scheduled campaign ID (to resolve company list).
        profile_id:     UUID of the profile (for emails_sent table name).
        profile_name:   Human-readable name (for template/config lookup).
        config:         The app's ConfigManager. Test Mode is read from it before
            every mail, so it must be the live object, never a copy.
        db:             Active database manager.
    """

    log = pyqtSignal(str)
    phase_changed = pyqtSignal(str)           # 'imap' | 'sending' | 'done'
    progress = pyqtSignal(int, int)           # (current, total) during send
    # Named ``finished_stats`` (not ``finished``) so the built-in
    # ``QThread.finished`` stays available for safe disposal.
    finished_stats = pyqtSignal(int, int, int)  # (followup_id, sent, failed)
    error = pyqtSignal(int, str)              # (followup_id, message)

    def __init__(
        self,
        followup_id: int,
        campaign_id: int | None,
        profile_id: str,
        profile_name: str,
        config,
        db,
        email_sent_ids: list[int] | None = None,
        delay_seconds: int | None = None,
    ) -> None:
        super().__init__()
        self.followup_id = followup_id
        self.campaign_id = campaign_id          # None for manual followups
        self.email_sent_ids = email_sent_ids    # set for manual followups
        self.delay_seconds_override = delay_seconds  # None = use profile default
        self.profile_id = profile_id
        self.profile_name = profile_name
        self.config = config
        self.db = db          # swapped for a dedicated connection in run()
        self._shared_db = db
        self._running = True
        # Pause/resume support so this worker behaves like EmailWorker when
        # shown as a live card in the Active tab (CampaignManagerTab).
        self._paused = False
        self._resume_event = threading.Event()
        self._resume_event.set()
        # Guard so finished_stats is emitted exactly once across every exit
        # path (normal completion, early stop, nothing-to-send).
        self._finished_emitted = False
        # True only when the run went all the way through (every company
        # handled, or nothing left to send). A stopped run is not complete:
        # the owner marks it failed so Reschedule can finish the rest.
        self._run_complete = False
        #: True when the run ended early because the follow-up brake was set.
        self.stopped_by_brake = False
        #: Why no more mails could be sent, when that ended the run early.
        self.stopped_because = ""

        # Per-profile DB tables are keyed by the profile UUID, not the
        # human-readable name. Fall back to profile_name for legacy rows
        # where profile_id was not stored.
        self._db_profile: str = profile_id or profile_name

        # Resolved lazily in run()
        self._smtp_config: dict = {}
        self._profile_data: dict = {}
        #: The mailbox groups this run's reply check covers; resolved in
        #: _resolve_profile_config from the profile found by UUID.
        self._reply_groups: list = []
        self._campaign_settings: dict = {}
        self._template_profile: str = profile_name

    # =========================================================================
    # ENTRY POINT
    # =========================================================================

    def run(self) -> None:
        own_db = None
        try:
            # Dedicated DB connection — this worker (incl. its inline IMAP
            # check) writes from its own thread; never share the GUI connection.
            self.db, own_db = WorkerBase.open_dedicated_db(self._shared_db)
            self._resolve_profile_config()
            self._run_impl()
            # Safety net: if the run was stopped early (e.g. during the IMAP
            # phase) it returns without emitting — guarantee a single
            # finished_stats so the owner cleans up the Active card and DB row.
            self._emit_finished(0, 0)
        except Exception as exc:
            logger.error(
                f"FollowupScheduledWorker followup #{self.followup_id} crashed: {exc}",
                exc_info=True,
            )
            self.error.emit(self.followup_id, str(exc))
        finally:
            if own_db is not None:
                own_db.disconnect()
            self.db = self._shared_db

    def stop(self) -> None:
        self._running = False
        self._resume_event.set()  # unblock any pause-wait so the thread can exit

    def pause(self) -> None:
        """Pause sending; the send loop blocks at the next email until resumed."""
        self._paused = True
        self._resume_event.clear()
        self.log.emit("Paused")

    def resume(self) -> None:
        """Resume a paused send loop."""
        self._paused = False
        self._resume_event.set()
        self.log.emit("Resumed")

    def is_paused(self) -> bool:
        """Public read-only view of the paused state (for the Active card)."""
        return self._paused

    def ran_to_completion(self) -> bool:
        """True when every company was handled (or nothing was left to send).

        False after a Stop: the remaining companies are still at sent_1 and
        the followup must stay re-runnable instead of being filed completed.
        """
        return self._run_complete

    def _wait_if_paused(self) -> None:
        """Block while paused, returning once resumed or stopped."""
        while self._paused and self._running:
            self._resume_event.wait(timeout=1)
            self._check_brake()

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

    def _emit_finished(self, sent: int, failed: int) -> None:
        """Emit finished_stats exactly once, regardless of exit path."""
        if self._finished_emitted:
            return
        self._finished_emitted = True
        self.finished_stats.emit(self.followup_id, sent, failed)

    # =========================================================================
    # MAIN FLOW
    # =========================================================================

    def _run_impl(self) -> None:
        if self.email_sent_ids is not None:
            self._run_impl_manual()
        else:
            self._run_impl_campaign()

    def _run_impl_campaign(self) -> None:
        """Auto-followup path: resolve companies from scheduled_campaign_companies."""
        self.log.emit("Loading sent companies for this campaign…")
        sent_rows = self.db.scheduled.get_scheduled_campaign_companies(
            self.campaign_id, status="sent"
        )
        company_ids = {r["company_id"] for r in sent_rows}
        if not company_ids:
            self.log.emit("No sent companies found — nothing to follow up.")
            self._run_complete = True
            self._emit_finished(0, 0)
            return

        self.log.emit(f"Found {len(company_ids)} sent companies.")

        if not self._running:
            return
        self.phase_changed.emit("imap")
        self.log.emit("Starting IMAP check for replies…")
        self._run_imap_check(
            lambda rec: rec.get("company_id") in company_ids
        )

        if not self._running:
            return

        self.log.emit("Loading companies still pending followup…")
        all_followup = self.db.followups.get_companies_for_followup(
            days_since_sent=0, profile_name=self._db_profile
        )
        companies = [c for c in all_followup if c["company_id"] in company_ids]

        if not companies:
            self.log.emit("All companies already replied — no followup emails to send.")
            self._run_complete = True
            self._emit_finished(0, 0)
            return

        self.log.emit(f"{len(companies)} companies eligible for followup email.")

        if not self._running:
            return
        self.phase_changed.emit("sending")
        sent, failed = self._run_send(companies)
        self.phase_changed.emit("done")
        self._emit_finished(sent, failed)

    def _run_impl_manual(self) -> None:
        """Manual-followup path: resolve companies from stored email_sent_ids."""
        if not isinstance(self.email_sent_ids, list):
            self.log.emit("Manual followup: invalid email_sent_ids — aborting.")
            self._emit_finished(0, 0)
            return
        self.log.emit(f"Manual followup: loading {len(self.email_sent_ids)} selected emails…")

        # IMAP check scoped to these specific email_sent_ids company_ids
        # (load full rows first to get company_ids for IMAP index)
        companies_pre = self.db.followups.get_companies_for_followup_by_ids(
            self.email_sent_ids, profile_name=self._db_profile
        )
        target_ids = {c["email_sent_id"] for c in companies_pre}

        if not target_ids:
            self.log.emit("None of the selected emails are still at sent_1 — nothing to send.")
            self._run_complete = True
            self._emit_finished(0, 0)
            return

        if not self._running:
            return
        self.phase_changed.emit("imap")
        self.log.emit("Starting IMAP check for replies…")
        self._run_imap_check(lambda rec: rec.get("id") in target_ids)

        if not self._running:
            return

        # Re-query after IMAP — some may now be in_process
        self.log.emit("Reloading after IMAP check…")
        companies = self.db.followups.get_companies_for_followup_by_ids(
            self.email_sent_ids, profile_name=self._db_profile
        )

        if not companies:
            self.log.emit("All selected companies already replied — nothing to send.")
            self._run_complete = True
            self._emit_finished(0, 0)
            return

        self.log.emit(f"{len(companies)} companies eligible for followup email.")

        if not self._running:
            return
        self.phase_changed.emit("sending")
        sent, failed = self._run_send(companies)
        self.phase_changed.emit("done")
        self._emit_finished(sent, failed)

    # =========================================================================
    # IMAP CHECK (workers.reply_scanner, scoped to this followup's emails)
    # =========================================================================

    def _run_imap_check(self, in_scope) -> None:
        """Mark this followup's answered emails as 'in_process'.

        Args:
            in_scope: Predicate on a pending emails_sent row — True for the
                rows this followup would email.

        Raises:
            ReplyCheckError: The check could not be completed. Propagates on
                purpose: run() turns it into ``error`` and the followup is
                marked failed without a single email going out — sending
                blind is how a firm that already answered gets a followup.
        """
        # The scan covers the whole MAILBOX, not only this followup's rows and
        # not only this profile: a reply threads to one Message-ID, and an ID
        # outside the scope would make the answer unrecognisable while the
        # firm's in-scope row still got its followup. Everything matched is
        # marked - an answer is an answer, whichever followup was asking - and
        # the wider scope is what makes advancing the watermark safe.
        pending_emails = self.db.sending.get_pending_emails(profile_name=self._db_profile)
        in_scope_rows = [e for e in pending_emails if in_scope(e)]
        if not in_scope_rows:
            self.log.emit("IMAP: no pending emails for this followup.")
            return

        if not self._reply_groups:
            raise ReplyCheckError(
                "reply mailbox not set up: IMAP server, user or password missing"
            )
        self.log.emit(
            f"IMAP: checking for replies "
            f"({len(in_scope_rows)} email(s) in this followup)…"
        )

        answered: list = []
        report = ReplyCheck(self.db).run(
            self._reply_groups,
            is_stopped=lambda: not self._running,
            on_error="raise",
            on_recorded=answered.append,
        )
        if not self._running:
            return
        in_scope_ids = {e.get("id") for e in in_scope_rows}
        answered_here = [r for r in answered if r.get("id") in in_scope_ids]
        self.log.emit(
            f"IMAP: {report.scanned} message(s) checked - {report.recorded} "
            f"reply/replies found and marked "
            f"({len(answered_here)} of them in this followup)."
        )
        if report.marks_withheld:
            logger.info(
                f"Followup #{self.followup_id}: {'; '.join(report.marks_withheld)}"
            )
        try:
            self.db.followups.update_scheduled_followup(self.followup_id, imap_done=1)
        except Exception as exc:
            logger.warning(f"Could not flag imap_done on followup #{self.followup_id}: {exc}")

    # =========================================================================
    # SEND PHASE (mirrors FollowupSendWorker._send_followup)
    # =========================================================================

    def _run_send(self, companies: list[dict]) -> tuple[int, int]:
        """Send followup emails to *companies*. Returns (sent, failed)."""
        sent = 0
        failed = 0
        total = len(companies)
        if self.delay_seconds_override is not None:
            delay = int(self.delay_seconds_override)
        else:
            delay = int(self._campaign_settings.get("delay_between_emails", 120))

        handled = 0
        unknown, not_taken = UnknownOutcomes(), NotTakenInARow()
        for i, company in enumerate(companies):
            self._check_brake()
            self._wait_if_paused()
            if not self._running:
                break
            name = company.get("company_name", "Unknown")
            # The list was loaded before the delays began; a reply may have
            # been marked since (manual IMAP check, another PC). Re-read.
            status = self.db.sending.get_email_status(
                company.get("email_sent_id"), profile_name=self._db_profile
            )
            if status != "sent_1":
                handled += 1
                logger.info(
                    f"[{i+1}/{total}] Skipping {name}: status is now {status!r}, "
                    f"not sent_1 (replied or changed meanwhile)"
                )
                self.progress.emit(i + 1, total)
                continue
            self.log.emit(f"Sending followup to {name}… ({i + 1}/{total})")
            company["_bcc_copy"] = bcc_copy_due(i, total)
            outcome = self._send_counted(
                company, f"[{i+1}/{total}]", (unknown, not_taken), i == total - 1)
            if outcome == "stopped":
                break  # nothing went out: the firm stays at sent_1
            if outcome == "sent":
                sent += 1
            else:
                failed += 1
            # Its firm stays at sent_1: ran_to_completion is False, and the
            # window is not consumed.
            if outcome != "stop":
                handled += 1
            if outcome in ("stop", "outage"):
                break

            self.progress.emit(i + 1, total)

            if i < total - 1 and self._running:
                self._sleep(delay)

        self._run_complete = handled == total
        self.log.emit(f"Send phase complete: sent={sent}, failed={failed}")
        return sent, failed

    def _send_counted(
        self, company: dict, position: str,
        rows: tuple[UnknownOutcomes, NotTakenInARow], last: bool,
    ) -> str:
        """Send one follow-up and tell the run what came of it.

        Args:
            company: The firm's row.
            position: Where it is in the run, for the log.
            rows: The unknown outcomes and the follow-ups not taken, in a row so far.
            last: Whether no firm comes after it.

        Returns:
            As :func:`workers.followup_email_builder.send_counted`. For
            ``"stop"`` and ``"outage"`` it sets ``stopped_because``.
        """
        name = company.get("company_name", "Unknown")
        outcome, text = send_counted(
            lambda: self._send_one(company, self._profile_data),
            lambda: not self._running, *rows, last)
        if outcome == "sent":
            logger.info(f"{position} Scheduled followup sent to {name}")
        elif outcome == "stopped":
            logger.info(f"{position} Stopped before the followup to {name} went out")
        else:
            logger.error(f"{position} Scheduled followup not sent to {name}: {text}")
        if outcome in ("stop", "outage"):
            self.stopped_because = text
            self.log.emit(f"⚠️ Sending stopped: {text}")
        return outcome

    def _send_one(self, company_data: dict, profile_data: dict) -> None:
        """Build and send one threaded followup email (same logic as FollowupSendWorker)."""
        original_message_id = company_data.get("smtp_message_id", "")
        if not original_message_id:
            raise ValueError("Missing smtp_message_id — cannot thread followup")

        if not original_message_id.startswith("<"):
            original_message_id = "<" + original_message_id
        if not original_message_id.endswith(">"):
            original_message_id = original_message_id + ">"

        # Before Test Mode is read: this may wait, and Stop and the brake end the wait.
        loader, sig_html, sig_mime_parts, sig_text = read_profile_files(
            self._template_profile, profile_data, self._is_stopped
        )

        test_mode = self.config.settings.test_mode.enabled
        test_email = self.config.settings.test_mode.test_email.strip()

        # One address, also for a first mail recorded with a list of them.
        firm_email = first_address(company_data.get("email"))
        recipient_email = firm_email
        if test_mode:
            # Test Mode without a test address must refuse, never fall
            # through to the real recipient (email_1 refuses the same way).
            if not test_email:
                raise ValueError("Test Mode is on but no test email address is set")
            recipient_email = test_email
        if not recipient_email:
            raise ValueError("No recipient email")

        recipient_name = company_data.get("company_name", "Unknown")

        sent_at = company_data.get("sent_at")
        if sent_at and isinstance(sent_at, str):
            try:
                sent_at = datetime.fromisoformat(sent_at)
            except Exception:
                sent_at = None

        datum_schreiben_1 = company_data.get("letter_date_1", "")
        datum_schreiben_2 = company_data.get("letter_date_2", "")

        if sent_at and hasattr(sent_at, "strftime"):
            datum_email_1 = sent_at.strftime("%d.%m.%Y")
            uhrzeit_email_1 = sent_at.strftime("%H:%M")
        else:
            datum_email_1 = datetime.now().strftime("%d.%m.%Y")
            uhrzeit_email_1 = datetime.now().strftime("%H:%M")

        ceo_name = company_data.get("ceo_name", "") or ""
        ceo_gender = (company_data.get("ceo_gender") or "").strip()
        ceo_last_name = ceo_name.split()[-1] if ceo_name and " " in ceo_name else ceo_name
        # Judged on the full name: a surname that reads like a salutation
        # ("Volkmar Herr") is still a surname.
        if not is_usable_person_name(ceo_name):
            ceo_last_name = ""

        # Neutral when the gender is unknown — see followup_worker for why
        # guessing "Herr" here misgenders real recipients.
        anrede_title = gendered_salutation(ceo_gender)
        if ceo_last_name and anrede_title and ceo_name != "Damen und Herren":
            anrede_short = f"{ceo_gender} {ceo_last_name}"
            anrede_line = f"{anrede_title} {ceo_last_name},"
        else:
            anrede_short = "Damen und Herren"
            anrede_title = "Sehr geehrte"
            anrede_line = "Sehr geehrte Damen und Herren,"

        company_data["anrede_line"] = anrede_line
        company_data["anrede_short"] = anrede_short

        # Firm's own value only — the global config holds the ACTIVE profile's
        # terminlink, which may belong to a different firm.
        terminlink = self._campaign_settings.get("terminlink", "")

        engine = TemplateEngine()

        context = {
            "anrede_short": anrede_short,
            "anrede_line": anrede_line,
            "anrede_title": anrede_title,
            "datum_schreiben_1": datum_schreiben_1,
            "datum_schreiben_2": datum_schreiben_2,
            "datum_email_1": datum_email_1,
            "uhrzeit_email_1": uhrzeit_email_1,
            "terminlink": terminlink,
            **pdf_context(company_data),
        }

        email_body = engine.render(loader.get_template("email_2"), context)

        original_subject = (
            self._campaign_settings.get("email_subject") or DEFAULT_EMAIL_SUBJECT
        )
        subject = f"Re: {original_subject}"

        msg = MIMEMultipart("mixed")
        smtp = self._smtp_config
        msg["From"] = email.utils.formataddr((
            smtp.get("from_name", "") or "",
            smtp["from_email"],
        ))
        msg["To"] = recipient_email
        msg["Subject"] = subject
        new_message_id = email.utils.make_msgid(
            domain=smtp["from_email"].split("@")[-1]
        )
        msg["Message-ID"] = new_message_id
        # RFC 5322 requires Date; smtplib does not add it (SpamAssassin
        # MISSING_DATE = +1.4).
        msg["Date"] = email.utils.formatdate(localtime=True)
        msg["In-Reply-To"] = original_message_id
        msg["References"] = original_message_id
        msg[MAIL_ID_HEADER] = new_message_id

        # Silent BCC — monitoring copy, invisible to the recipient.
        silent_bcc = normalize_bcc(smtp.get("silent_bcc"))
        if silent_bcc and company_data.get("_bcc_copy", True):
            msg["BCC"] = ", ".join(silent_bcc)
            logger.info(f"📬 Silent BCC (scheduled followup): {', '.join(silent_bcc)}")

        # Reconstruct the original email_1 as a quote below email_2 (same as the
        # manual followup sender). Without this the second email goes out with
        # only its own body — no copy of the first letter. Reproduce when email_1
        # was static or its AI text is stored; skip only when AI text is missing.
        reproduce_email1 = should_reproduce_email1(company_data, loader)
        quote_html = ""
        quote_plain = ""
        if reproduce_email1:
            try:
                quote_html = build_quote_html(
                    company_data, sent_at, self._smtp_config,
                    self._campaign_settings, self.config,
                    loader, sig_html,
                )
                quote_plain = build_quote_plain(
                    company_data, sent_at, self._smtp_config,
                    self._campaign_settings, self.config, loader,
                )
                logger.info(
                    f"email_1 quote rebuilt for {recipient_name} "
                    f"({len(quote_html)} chars HTML, {len(quote_plain)} chars plain)"
                )
            except Exception as _e:
                logger.warning(
                    f"Could not build email_1 quote for {recipient_name}: {_e}",
                    exc_info=True,
                )
        else:
            logger.info(
                f"email_1 quote skipped for {recipient_name}: email_1 uses "
                f"{{ki_url_text}} but no usable ki_text was stored"
            )

        # Invisible reply marker, carrying this mail's token AND the first
        # mail's: an answer to either one is then identifiable from the body
        # alone (workers.reply_scanner).
        ref_marker = hidden_ref_html(new_message_id, original_message_id)
        html_email = html_document(
            f"<div dir=\"ltr\">"
            f"{markdown_to_html(email_body)}"
            f"{sig_html}"
            f"</div>"
            f"{quote_html}"
            f"{ref_marker}"
        )
        # Signature sits between body and quote in both alternatives so the
        # plain part is not left without the sender's contact block.
        plain_text = (
            markdown_to_text(email_body)
            + (f"\n\n{sig_text}" if sig_text else "")
            + quote_plain
        )

        msg.attach(build_body_node(plain_text, html_email, sig_mime_parts))

        # Re-attach the PDF letters that the original email carried (0/1/2),
        # regenerated from stored ki_text — same reproduce decision as the
        # email_1 quote above.
        if reproduce_email1:
            try:
                pdf_paths = generate_followup_pdfs(
                    company_data, self._resolve_pdf_dir(),
                    self._campaign_settings, self.config, loader,
                )
                try:
                    for pdf_path in pdf_paths:
                        with open(pdf_path, "rb") as f:
                            part = MIMEApplication(f.read(), _subtype="pdf")
                            part.add_header(
                                "Content-Disposition", "attachment",
                                filename=os.path.basename(pdf_path),
                            )
                            msg.attach(part)
                finally:
                    discard_generated_pdfs(pdf_paths)
                logger.info(f"   Attached {len(pdf_paths)} PDF(s) to scheduled followup")
            except LetterDefect:
                # The followup exists to re-attach the original letters. If they
                # cannot be produced correctly, sending the mail without them is
                # a silent downgrade of exactly the kind this refusal exists to
                # stop — the caller counts it as "not sent" and logs the reason.
                raise
            except Exception as _e:
                logger.warning(
                    f"   PDF generation failed for {recipient_name}: {_e}"
                )

        unknown = deliver(self._smtp_config, msg, is_stopped=self._is_stopped,
                          is_paused=lambda: self._paused)

        # Test Mode: the firm itself got no followup, so its row stays open.
        if recipient_email.lower() == firm_email.lower():
            # Already delivered — a failing write may not surface as "not sent",
            # or the company is queued for a second followup (see FollowupWorker).
            WorkerBase.record_delivery(
                self.db,
                lambda: self.db.sending.mark_followup_sent(
                    company_id=company_data["company_id"],
                    recipient_email=recipient_email,
                    recipient_name=recipient_name,
                    smtp_message_id=new_message_id,
                    original_message_id=original_message_id,
                    letter_date_1=datum_schreiben_1,
                    letter_date_2=datum_schreiben_2,
                    status="sent_2",
                    profile_name=self._db_profile,
                    email_sent_id=company_data.get("email_sent_id"),
                    error_message=str(unknown) if unknown else None,
                ),
                journal_entry={
                    "channel": "followup_scheduled",
                    "company_id": company_data.get("company_id"),
                    "recipient_email": recipient_email,
                    "smtp_message_id": new_message_id,
                    "profile_name": self._db_profile,
                },
            )
        if unknown:
            raise unknown

    # =========================================================================
    # CONFIG / PROFILE HELPERS
    # =========================================================================

    def _resolve_profile_config(self) -> None:
        """Load SMTP config, campaign settings and signature data from the profile."""
        try:
            from shared.campaign_run_config import build_smtp_config
            from shared.profile_manager import ProfileManager
            from workers.template_loader import TemplateLoader
            pm = ProfileManager(self.config, TemplateLoader())

            # The UUID decides, exactly like MainWindow._followup_reply_problem
            # which cleared this followup to run: the per-profile tables are
            # keyed by it, and a name can be given to a different profile after
            # a rename — resolving by name first would then send from one firm
            # and check another firm's mailbox for replies.
            # Legacy rows stored the UUID in profile_name; that still resolves.
            name = self.profile_name
            resolved = pm.get_profile_name_by_id(self.profile_id) if self.profile_id else None
            if not resolved and name not in pm.list_profiles():
                resolved = pm.get_profile_name_by_id(name)
            if resolved and resolved != name:
                logger.info(
                    f"Followup #{self.followup_id}: profile '{name}' resolved to "
                    f"'{resolved}' by id"
                )
            name = resolved or name
            self._template_profile = name

            profile_data = self._profile_data = pm.load_profile_for_sending(name)
            self._smtp_config = build_smtp_config(profile_data, self.config)
            # Resolved from the profile this run actually belongs to, which was
            # found by UUID above - not from whichever profile happens to be
            # active in the GUI. The whole mailbox, co-tenant profiles included:
            # see workers.reply_check on why a narrower pass cannot be trusted
            # with the watermark.
            self._reply_groups = groups_for_profile(pm, self.config, self._db_profile)
            # Profile values win; unset ones fall through to global config. Only
            # None and "" mean unset: a delay of 0 is an answer, and dropping it
            # would hand this run the delay of whichever profile is active.
            self._campaign_settings = {
                k: v
                for k, v in profile_data.get("campaign", {}).items()
                if v is not None and v != ""
            }
            for k, v in self.config.settings.campaign.model_dump().items():
                self._campaign_settings.setdefault(k, v)

            # Subject and terminlink belong to the firm and must never come
            # from the global config — that holds whichever profile is active
            # right now, possibly another firm's. A campaign followup uses the
            # values frozen into its campaign: the subject email_1 went out with.
            profile_campaign = profile_data.get("campaign", {})
            frozen = self._parent_campaign_settings()
            self._campaign_settings["email_subject"] = (
                frozen.get("email_subject")
                or profile_campaign.get("email_subject")
                or DEFAULT_EMAIL_SUBJECT
            )
            self._campaign_settings["terminlink"] = (
                frozen["terminlink"] if "terminlink" in frozen
                else profile_campaign.get("terminlink", "")
            )
        except Exception as exc:
            logger.error(f"Could not load profile config for '{self.profile_name}': {exc}")
            raise

    def _parent_campaign_settings(self) -> dict:
        """Settings frozen into the parent scheduled campaign ({} if none)."""
        if not self.campaign_id:
            return {}
        try:
            campaign = self.db.scheduled.get_scheduled_campaign(self.campaign_id) or {}
            parsed = json.loads(campaign.get("campaign_settings") or "{}")
            return parsed if isinstance(parsed, dict) else {}
        except Exception as exc:
            logger.warning(
                f"Followup #{self.followup_id}: parent campaign settings unreadable: {exc}"
            )
            return {}

    def _resolve_pdf_dir(self) -> str:
        """Absolute PDF output directory for this run."""
        from shared.campaign_run_config import resolve_pdf_dir

        return resolve_pdf_dir(self.config)

    def _sleep(self, seconds: int) -> None:
        for _ in range(seconds):
            self._check_brake()
            if not self._running:
                return
            time.sleep(1)
