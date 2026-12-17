#!/usr/bin/env python3
"""
ContactFormSender — QThread worker that submits contact forms for companies
whose forms have been analysed and stored in the contact_forms table.

Responsibilities:
  - Submit forms for companies with status='ready' in contact_forms
  - Inline prepare for not-yet-ready companies (non-fast mode / start mode)
  - Fallback: if a ready form fails, re-analyse inline and retry once
  - Write results via db.forms.mark_form_result_atomic()

All submission logic lives in ContactFormEngine (workers/contact_form_engine.py).
This class is the QThread orchestrator: loop control, signals, stats.
"""

import logging
import threading
import time
from typing import Dict, List, Optional, Tuple

from PyQt6.QtCore import QThread, pyqtSignal

from shared.delivery_outcome import may_have_arrived, shown_error
from shared.i18n import tr
from shared.i18n_keys import K
from shared.llm.errors import ErrorKind, LLMError, no_answer_now
from shared.llm.gate import Gate
from workers.contact_form_engine import STOPPED, ContactFormEngine
from workers.worker_base import WorkerBase

logger = logging.getLogger(__name__)


class ContactFormSender(QThread):
    """Background worker: submit contact forms using pre-analysed form data.

    Two modes depending on the fast_mode constructor parameter:
      fast_mode=True:  only processes status='ready' companies, delay=0.
                       Used by the "Send ready" button.
      fast_mode=False: analyses not-yet-ready companies inline, uses
                       configurable human delay. Used by the "Start" button.

    Attributes:
        progress (pyqtSignal): Emits (current: int, total: int).
        status_update (pyqtSignal): Emits a status message string.
        form_sent (pyqtSignal): Emits the company dict on success.
        form_failed (pyqtSignal): Emits (company dict, error message str).
        form_skipped (pyqtSignal): Emits (company dict, skip reason str).
        stats_update (pyqtSignal): Emits running {'sent', 'failed', 'skipped'} totals.
        done (pyqtSignal): Emitted when all companies have been processed. Named
            ``done`` (not ``finished``) so the built-in ``QThread.finished``
            stays available for safe disposal.
    """

    progress           = pyqtSignal(int, int)
    status_update      = pyqtSignal(str)
    form_sent          = pyqtSignal(dict)
    form_failed        = pyqtSignal(dict, str)
    form_skipped       = pyqtSignal(dict, str)
    stats_update       = pyqtSignal(dict)
    done               = pyqtSignal()
    # Campaign-manager signals
    delay_started      = pyqtSignal(int)   # seconds until next form submission
    rate_limit_started = pyqtSignal(int)   # seconds of 429 wait (Gemini)
    rate_limit_ended   = pyqtSignal()      # 429 wait over

    def __init__(
        self,
        companies: List[Dict],
        campaign_dates: dict,
        db_manager,
        analyzer,
        profile_sender: Dict,
        form_subject: str,
        request_timeout: int,
        delay_between_forms: int,
        fast_mode: bool = False,
        profile_name: Optional[str] = None,
        terminlink: str = "",
    ):
        """
        Args:
            companies:           rows from db.forms.get_companies_for_forms_sender() or
                                 db.forms.get_companies_for_forms_start()
            campaign_dates:      {'letter_1_date': date, 'letter_2_date': date}
            db_manager:          The connected ``Database``
            analyzer:            ContactFormAnalyzer instance (DI)
            fast_mode:           True → skip non-ready; False → inline prepare
            profile_name:        profile UUID for per-profile DB table routing
            profile_sender:      per-profile sender dict (name/email/phone/company).
            terminlink:          booking link for this campaign's profile.
            form_subject:        contact form subject line.
            request_timeout:     HTTP timeout in seconds.
            delay_between_forms: seconds between submissions.
        """
        super().__init__()

        self.companies    = companies
        self.campaign_dates = campaign_dates
        self.db           = db_manager   # swapped for a dedicated connection in run()
        self._shared_db   = db_manager
        self.analyzer     = analyzer
        self.fast_mode    = fast_mode
        self.profile_name = profile_name

        self.delay    = 5 if fast_mode else delay_between_forms

        self._engine = ContactFormEngine(
            sender=profile_sender,
            form_subject=form_subject,
            timeout=request_timeout,
            terminlink=terminlink,
            campaign_dates=campaign_dates,
            db=db_manager,
            profile_name=profile_name,
        )

        self._stats      = {'sent': 0, 'failed': 0, 'skipped': 0}
        self._stats_lock = threading.Lock()
        self._running    = False
        self._paused     = False
        if analyzer is not None:  # the LLM client's waits end on this run's Stop
            analyzer.gate = Gate(lambda: not self._running, lambda: self._paused)

        logger.info(
            f"ContactFormSender ready — {len(companies)} companies, "
            f"fast_mode={fast_mode}, delay={self.delay}s"
        )
        logger.info(
            f"   Sender config → name={profile_sender.get('name')!r}, "
            f"email={profile_sender.get('email')!r}, "
            f"phone={profile_sender.get('phone')!r}, "
            f"company={profile_sender.get('company')!r}"
        )

    # =========================================================================
    # MAIN LOOP
    # =========================================================================

    def run(self):
        """Process companies sequentially: prepare (if needed) → submit → fallback → delay."""
        self._running = True
        total = len(self.companies)
        own_db = None

        logger.info(f"🚀 ContactFormSender started — {total} companies")
        self.status_update.emit(f"Starting form submission for {total} companies…")

        try:
            # Dedicated DB connection — this worker (and its engine) write from
            # their own thread; the GUI connection must not be shared across
            # threads. Route both self.db and the engine to it.
            self.db, own_db = WorkerBase.open_dedicated_db(self._shared_db)
            self._engine.db = self.db

            for i, company in enumerate(self.companies):

                if not self._check_continue():
                    break

                name = company.get('name', '?')
                self.status_update.emit(f"Submitting {i + 1}/{total}: {name}")

                # ── fast mode: skip anything that is not ready ───────────────
                if self.fast_mode and company.get('form_status') != 'ready':
                    self._skip(company, 'not_ready')
                    self.stats_update.emit(dict(self._stats))
                    self.progress.emit(i + 1, total)
                    continue

                # ── inline prepare for not-yet-ready (start mode) ────────────
                if not self.fast_mode and company.get('form_status') != 'ready':
                    company = self._inline_prepare(company)
                    if company is None:
                        self.stats_update.emit(dict(self._stats))
                        self._human_delay()
                        self.progress.emit(i + 1, total)
                        continue

                # ── prepare template variables ───────────────────────────────
                self._prepare_template_variables(company)

                # ── submit ───────────────────────────────────────────────────
                success, msg = self._submit_form(company)
                if msg == STOPPED:
                    break

                # ── fallback: re-analyse and retry once ──────────────────────
                if not success and not may_have_arrived(msg):
                    logger.info(f"⟳ [{i + 1}/{total}] {name} failed ({msg}), re-analysing…")
                    company = self._inline_prepare(company)
                    if company is not None:
                        success, second = self._submit_form(company)
                        msg = msg if second == STOPPED else second

                # A firm the re-analysis dropped (None) has success False.
                if success and company is not None:
                    self._mark_sent(company)
                    self.form_sent.emit(company)
                    logger.info(f"✅ [{i + 1}/{total}] {name}: {msg}")
                elif company is not None:
                    self._mark_failed(company, msg)
                    self.form_failed.emit(company, msg)
                    logger.error(f"❌ [{i + 1}/{total}] {name}: {shown_error(msg)}")

                self.stats_update.emit(dict(self._stats))
                self.progress.emit(i + 1, total)
                self._human_delay()

        except LLMError as exc:  # only what _inline_prepare lets through
            self._stopped_for_the_ai(exc)
        else:
            self.status_update.emit("Form submission complete")
        finally:
            if own_db is not None:
                own_db.disconnect()
            self.db = self._shared_db
            self._engine.db = self._shared_db
            logger.info(
                f"✅ ContactFormSender finished — "
                f"sent={self._stats['sent']} "
                f"failed={self._stats['failed']} "
                f"skipped={self._stats['skipped']}"
            )
            self.done.emit()

    # =========================================================================
    # ENGINE DELEGATION
    # =========================================================================

    def _prepare_template_variables(self, company: dict) -> None:
        """Delegate to engine: populate anrede_short, dates, terminlink in-place."""
        self._engine.prepare_template_variables(company)

    def _submit_form(self, company: dict) -> Tuple[bool, str]:
        """Delegate to engine: submit the contact form."""
        return self._engine.submit_form(company, lambda: not self._running)

    def _mark_sent(self, company: dict) -> None:
        """DB write via engine + increment local stats counter."""
        self._engine.mark_sent(company)
        with self._stats_lock:
            self._stats['sent'] += 1

    def _mark_failed(self, company: dict, error: str) -> None:
        """DB write via engine + increment local stats counter.

        A failed write is logged: nothing arrived, and the other firms still get theirs.
        """
        try:
            self._engine.mark_failed(company, error)
        except Exception as exc:
            logger.error(f"DB write failed after form failure for {company.get('name', '?')}: {exc}")
        with self._stats_lock:
            self._stats['failed'] += 1

    # =========================================================================
    # HELPERS — INLINE PREPARE
    # =========================================================================

    def _inline_prepare(self, company: dict) -> Optional[dict]:
        """Analyse a not-yet-ready company inline (start mode).

        Returns updated company dict on success, or None if not actionable,
        also when the analysis or its write failed: then it is not submitted.
        """
        website = company.get('website', '')
        logger.info(f"⚙️ Inline prepare for {company.get('name', '?')} — {website}")
        try:
            result = self.analyzer.analyze(website, firm=company.get('name', ''))
            self.db.forms.upsert_contact_form(company['company_id'], {**result, 'website': website})
        except Exception as exc:
            if no_answer_now(exc):
                raise  # not this firm's result: run() ends the run unmarked
            logger.error(f"Inline prepare failed for {company.get('name', '?')}: {exc}")
            self._skip(company, 'analyze_error')
            return None
        if result['status'] != 'ready':
            self._skip(company, result['status'])
            return None
        company.update({
            'form_status':      'ready',
            'form_action':      result['form_action'],
            'form_method':      result['form_method'],
            'form_fields':      result['form_fields'],
            'contact_page_url': result['contact_page_url'],
            # The homepage after redirects: the page's site counts as the firm's own.
            'final_url':        result.get('final_url'),
        })
        return company

    def _stopped_for_the_ai(self, exc: LLMError) -> None:
        """End the run because no AI entry can answer, or on Stop in an AI wait.

        The firm being analysed and the rest are not marked: their forms were
        never looked at, so they stay in the list for the next start.
        """
        if exc.kind is ErrorKind.STOPPED:
            logger.info("⏹️ ContactFormSender stopped while waiting for the AI")
            return
        logger.error(f"❌ ContactFormSender stopped, no AI entry can answer: {exc.db_message}")
        self.status_update.emit(tr(K.campaign.forms_stopped_no_ai))

    def _skip(self, company: dict, reason: str) -> None:
        """Record a skipped submission and emit form_skipped signal.

        Caller is responsible for emitting stats_update after this returns.
        """
        status_map = {
            'none':      'skipped_no_form',
            'captcha':   'skipped_captcha',
            'js_only':   'skipped_js',
            'not_ready': 'skipped_no_form',
        }
        db_status = status_map.get(reason, 'skipped_no_form')
        try:
            self.db.forms.mark_form_result_atomic(
                company['company_id'], db_status,
                skip_reason=reason, profile_name=self.profile_name,
            )
        except Exception as exc:
            logger.error(f"DB write failed for skipped {company.get('name', '?')}: {exc}")
        with self._stats_lock:
            self._stats['skipped'] += 1
        self.form_skipped.emit(company, reason)
        logger.info(f"⏭️ Skipped {company.get('name', '?')} — {reason}")

    # =========================================================================
    # FLOW CONTROL
    # =========================================================================

    def _check_continue(self) -> bool:
        """Block while paused; return False if stopped."""
        while self._paused and self._running:
            time.sleep(0.5)
        return self._running

    def _human_delay(self) -> None:
        """Interruptible delay between submissions (0 in fast_mode)."""
        if self.delay > 0:
            self.delay_started.emit(self.delay)
        for _ in range(self.delay):
            if not self._running:
                return
            while self._paused and self._running:
                time.sleep(0.5)
            time.sleep(1)

    @property
    def is_paused(self) -> bool:
        return self._paused

    def pause(self) -> None:
        self._paused = True
        logger.info("⏸️ ContactFormSender paused")
        self.status_update.emit("Paused")

    def resume(self) -> None:
        self._paused = False
        logger.info("▶️ ContactFormSender resumed")
        self.status_update.emit("Running")

    def stop(self) -> None:
        self._running = False
        self._paused  = False
        logger.info("⏹️ ContactFormSender stopped")
        self.status_update.emit("Stopped")
