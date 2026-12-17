#!/usr/bin/env python3
"""
CampaignOrchestrator — centralises worker creation, signal wiring, and
CampaignRegistry management for email and contact-form campaigns.

MainWindow is responsible only for UI dialogs, pre-flight validation, and
post-launch tab state.  Everything else (worker lifecycle, registry mutations,
signal routing with profile_id) lives here.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

import logging

from PyQt6.QtCore import QObject, pyqtSignal

from controllers.campaign_registry import CampaignRegistry, CampaignSession
from shared.campaign_run_config import CampaignRunConfig
from shared.llm.client import LLMClient, make_llm
from enrichment.contact_form_analyzer import ContactFormAnalyzer
from workers.contact_form_sender import ContactFormSender
from workers.desktop_app_adapter import DesktopAppContentAdapter
from workers.email_worker import EmailWorker
from workers.worker_base import wait_and_release

logger = logging.getLogger(__name__)


class CampaignOrchestrator(QObject):
    """Manages the full lifecycle of email and contact-form campaign workers.

    Responsibilities:
    - Prepare email content via DesktopAppContentAdapter.
    - Create EmailWorker / ContactFormSender with all signal wiring.
    - Add/update/remove sessions in CampaignRegistry.
    - Re-emit typed, profile-tagged signals for MainWindow UI handlers.

    MainWindow stays responsible for:
    - Pre-flight dialogs (confirm, warn, validation messages).
    - Post-launch tab UI state (set_campaign_active, update_progress, etc.).
    - Building a CampaignRunConfig via build_campaign_run_config() before calling
      launch_email() or launch_forms() — all per-profile settings are frozen there.
    """

    # --- Email signals (profile_id prefixed for multi-profile routing) ---
    email_sent = pyqtSignal(str, dict)               # pid, company
    email_failed = pyqtSignal(str, dict, str)        # pid, company, error
    email_finished = pyqtSignal(str, dict)           # pid, stats

    # --- Inline form signals (emitted by EmailWorker when send_forms=True) ---
    email_form_sent = pyqtSignal(str, dict)          # pid, company
    email_form_skipped = pyqtSignal(str, dict, str)  # pid, company, reason
    email_form_failed = pyqtSignal(str, dict, str)   # pid, company, error
    email_form_stats = pyqtSignal(str, int, int, int)  # pid, sent, skipped, failed

    # --- Forms signals (profile_id prefixed) ---
    forms_progress = pyqtSignal(str, int, int)       # pid, cur, tot
    forms_status = pyqtSignal(str, str)              # pid, msg
    forms_stats_updated = pyqtSignal(str, dict)      # pid, stats
    forms_sent = pyqtSignal(str, dict)               # pid, company
    forms_failed = pyqtSignal(str, dict, str)        # pid, company, error
    forms_skipped = pyqtSignal(str, dict, str)       # pid, company, reason
    forms_finished = pyqtSignal(str)                 # pid

    def __init__(
        self,
        db: Any,
        config: Any,
        profile_manager: Any,
        campaign_registry: CampaignRegistry,
        template_loader: Any,
        parent: QObject | None = None,
    ) -> None:
        """Initialise the orchestrator.

        Args:
            db: Active database manager (PostgreSQL).
            config: Application config object.
            profile_manager: ProfileManager for template access and the old
                per-profile Gemini keys.
            campaign_registry: Shared CampaignRegistry instance.
            template_loader: TemplateLoader for contact form templates.
            parent: Optional Qt parent.
        """
        super().__init__(parent)
        self._db = db
        self._config = config
        self._profile_manager = profile_manager
        self._registry = campaign_registry
        self._template_loader = template_loader

    def set_db(self, new_db: Any) -> None:
        """Update the DB reference after a reconnect.

        Args:
            new_db: New database manager instance.
        """
        self._db = new_db


    # =========================================================================
    # SHARED HELPERS
    # =========================================================================

    def _llm(self) -> LLMClient:
        """The process-wide LLM client, up to date with the current settings.

        Every run of the process shares it, so parallel campaigns (and the
        enrichers) share the entries' cooldowns and daily quotas. The old
        per-profile Gemini keys are appended to its list.
        """
        return make_llm(self._config.settings, self._profile_manager.profile_gemini_keys())

    def _make_analyzer(self) -> ContactFormAnalyzer:
        """A ContactFormAnalyzer on the process-wide LLM client."""
        return ContactFormAnalyzer(llm=self._llm())

    def _load_contact_templates(
        self,
        profile_name: str,
        text_snapshot: dict | None = None,
    ) -> dict:
        """Load contact form templates from snapshot or the live profile template set.

        When *text_snapshot* is provided (scheduled campaign), contact templates
        are read from there instead of disk so that a mid-session template edit
        cannot affect an already-scheduled campaign.

        Args:
            profile_name: Human-readable profile name (= template set name).
            text_snapshot: Optional ``_templates`` dict from campaign_settings.

        Returns:
            Dict of template key → template string. Missing versions are omitted.
        """
        if text_snapshot:
            templates: dict = {}
            for version in ("max", "long", "medium", "short"):
                key = f"contact_{version}"
                if key in text_snapshot:
                    templates[key] = text_snapshot[key]
            if templates:
                logger.info(
                    f"📄 Contact templates loaded from snapshot: {list(templates.keys())}"
                )
                return templates

        # Fallback: read from live disk (immediate campaigns or no snapshot).
        templates = {}
        for version in ("max", "long", "medium", "short"):
            try:
                templates[f"contact_{version}"] = self._template_loader.get_template(
                    f"contact_{version}", template_set=profile_name
                )
            except Exception as exc:
                logger.warning(f"Could not load contact_{version} template for '{profile_name}': {exc}")
        return templates

    # =========================================================================
    # EMAIL CAMPAIGN
    # =========================================================================

    def prepare_email_content(
        self,
        run_config: CampaignRunConfig,
        companies: list[dict],
    ) -> list[dict]:
        """Render templates/content for *companies* (thread-safe, no Qt objects).

        This is the slow half of an email launch — CampaignLauncher runs it
        in a background thread so the GUI never freezes on Start.

        Raises:
            Exception: If content generation fails — caller reports it.

        Args:
            run_config: Frozen per-profile settings snapshot.
            companies: Raw company dicts (not yet content-prepared).

        Returns:
            Prepared company dicts ready for :meth:`launch_email_prepared`.
        """
        # Extract frozen text templates from snapshot (scheduled campaigns only).
        text_snapshot: dict | None = run_config.campaign_settings.get("_templates") or None

        adapter = DesktopAppContentAdapter(
            campaign_dates=run_config.campaign_dates,
            config=self._config,
            template_set=run_config.profile_name,
            settings_override={
                "terminlink": run_config.terminlink,
                "letter_1_days_before": run_config.campaign_settings.get("letter_1_days_before"),
                "letter_2_days_before": run_config.campaign_settings.get("letter_2_days_before"),
                "pdf_count": run_config.campaign_settings.get("pdf_count", 2),
            },
            template_overrides=text_snapshot,
        )
        prepared = adapter.prepare_companies(companies, send_date=datetime.now())
        logger.info(
            f"Content generated: {len(prepared)} companies for profile '{run_config.profile_name}'"
        )
        return prepared

    def launch_email(
        self,
        run_config: CampaignRunConfig,
        companies: list[dict],
        scheduled_campaign_id: int | None = None,
    ) -> None:
        """Synchronous prepare + start (legacy path; blocks the caller).

        Prefer CampaignLauncher.launch_email() which runs the prepare step
        off-thread. Kept for compatibility with existing callers/tests.
        """
        prepared = self.prepare_email_content(run_config, companies)
        self.launch_email_prepared(run_config, prepared, scheduled_campaign_id)

    def launch_email_prepared(
        self,
        run_config: CampaignRunConfig,
        prepared: list[dict],
        scheduled_campaign_id: int | None = None,
    ) -> None:
        """Create EmailWorker for already-prepared content, register, start.

        MUST run on the GUI thread (creates QThread + registry session).

        Args:
            run_config: Frozen per-profile settings snapshot.
            prepared: Output of :meth:`prepare_email_content`.
            scheduled_campaign_id: DB id of the scheduled campaign, if any.
        """
        text_snapshot: dict | None = run_config.campaign_settings.get("_templates") or None

        forms_analyzer = (
            self._make_analyzer() if run_config.send_forms else None
        )
        contact_templates = (
            self._load_contact_templates(run_config.profile_name, text_snapshot)
            if run_config.send_forms
            else {}
        )

        worker = EmailWorker(
            companies=prepared,
            config=self._config,
            smtp_config=run_config.smtp,
            campaign_settings=run_config.campaign_settings,
            campaign_dates=run_config.campaign_dates,
            db_manager=self._db,
            pdf_dir=run_config.pdf_dir,
            test_mode=run_config.test_mode,
            test_email=run_config.test_email,
            profile_name=run_config.profile_id,
            pdf_profile_name=run_config.profile_name,
            gemini_config=run_config.gemini_config,
            llm=self._llm(),
            send_forms=run_config.send_forms,
            lead_mode=run_config.lead_mode,
            forms_analyzer=forms_analyzer,
            forms_sender=run_config.contact_forms_sender,
            forms_terminlink=run_config.terminlink,
            forms_timeout=run_config.contact_forms_timeout,
            forms_subject=run_config.contact_forms_subject,
            forms_templates=contact_templates,
            snapshot_dir=run_config.snapshot_dir,
            static_attachments=run_config.static_attachments,
        )

        pid = run_config.profile_id
        worker.progress.connect(
            lambda cur, tot, p=pid: self._on_email_progress(p, cur, tot)
        )
        worker.email_sent.connect(lambda c, p=pid: self._on_email_sent(p, c))
        worker.email_failed.connect(lambda c, e, p=pid: self._on_email_failed(p, c, e))
        worker.status_changed.connect(lambda msg, p=pid: self._on_email_status(p, msg))
        worker.delay_started.connect(lambda s, p=pid: self._on_email_delay(p, s))
        worker.rate_limit_started.connect(
            lambda s, p=pid: self._on_email_rate_limit_started(p, s)
        )
        worker.rate_limit_ended.connect(lambda p=pid: self._on_email_rate_limit_ended(p))
        worker.finished_stats.connect(lambda stats, p=pid: self._on_email_finished(p, stats))
        # Safe disposal: hold the worker alive until its QThread truly stops
        # (built-in finished); _on_email_finished only drops the registry session.
        wait_and_release(worker)
        if run_config.send_forms:
            worker.form_sent.connect(lambda c, p=pid: self._on_email_form_sent(p, c))
            worker.form_skipped.connect(
                lambda c, r, p=pid: self._on_email_form_skipped(p, c, r)
            )
            worker.form_failed.connect(
                lambda c, e, p=pid: self._on_email_form_failed(p, c, e)
            )
            worker.form_stats_update.connect(
                lambda s, sk, f, p=pid: self._on_email_form_stats(p, s, sk, f)
            )

        session = CampaignSession(
            profile_id=run_config.profile_id,
            profile_name=run_config.profile_name,
            campaign_type="email",
            worker=worker,
            total=len(prepared),
            company_ids=frozenset(
                int(c["company_id"]) for c in prepared if c.get("company_id")
            ),
            scheduled_campaign_id=scheduled_campaign_id,
        )
        self._registry.add_session(session)
        worker.start()

    # --- Email worker signal handlers ---

    def _on_email_progress(self, pid: str, cur: int, tot: int) -> None:
        self._registry.update_session(pid, current=cur, total=tot)

    def _on_email_sent(self, pid: str, company: dict) -> None:
        session = self._registry.get_session(pid)
        if session:
            self._registry.update_session(pid, sent=session.sent + 1)
        self.email_sent.emit(pid, company)

    def _on_email_failed(self, pid: str, company: dict, error: str) -> None:
        session = self._registry.get_session(pid)
        if session:
            self._registry.update_session(pid, failed=session.failed + 1)
        self.email_failed.emit(pid, company, error)

    def _on_email_status(self, pid: str, msg: str) -> None:
        # The worker also pauses itself (outage, login, quota, certificate):
        # the card then has to offer Resume, not a second Pause.
        session = self._registry.get_session(pid)
        if session is None:
            return
        paused = getattr(session.worker, "is_paused", session.is_paused)
        self._registry.update_session(pid, status_text=msg, is_paused=paused is True)

    def _on_email_delay(self, pid: str, secs: int) -> None:
        self._registry.update_session(
            pid, next_send_at=datetime.now() + timedelta(seconds=secs)
        )

    def _on_email_rate_limit_started(self, pid: str, secs: int) -> None:
        self._registry.update_session(
            pid, rate_limit_until=datetime.now() + timedelta(seconds=secs)
        )

    def _on_email_rate_limit_ended(self, pid: str) -> None:
        self._registry.update_session(pid, rate_limit_until=None)

    def _on_email_finished(self, pid: str, stats: dict) -> None:
        # Emit BEFORE remove_session so that MainWindow._on_email_finished_for
        # can still read session.scheduled_campaign_id from the registry.
        self.email_finished.emit(pid, stats)
        self._registry.remove_session(pid)

    def _on_email_form_sent(self, pid: str, company: dict) -> None:
        self.email_form_sent.emit(pid, company)

    def _on_email_form_skipped(self, pid: str, company: dict, reason: str) -> None:
        self.email_form_skipped.emit(pid, company, reason)

    def _on_email_form_failed(self, pid: str, company: dict, error: str) -> None:
        self.email_form_failed.emit(pid, company, error)

    def _on_email_form_stats(self, pid: str, sent: int, skipped: int, failed: int) -> None:
        self.email_form_stats.emit(pid, sent, skipped, failed)

    # =========================================================================
    # FORMS CAMPAIGN
    # =========================================================================

    def launch_forms(
        self,
        run_config: CampaignRunConfig,
        companies: list[dict],
        fast_mode: bool,
    ) -> bool:
        """Inject templates, create ContactFormSender, register session, and start.

        All per-profile settings come from run_config — no live config reads here.
        In Test Mode nothing starts: a form goes to the firm itself, never to
        the test address.

        Args:
            run_config: Frozen per-profile settings snapshot built by caller.
            companies: Company dicts already filtered by the caller.
            fast_mode: Skip per-send delays when True.

        Returns:
            True when the run started; False in Test Mode, for the caller to
            tell the user (``forms.locked_test_mode``).
        """
        if run_config.test_mode:
            logger.warning(f"Contact forms not started for '{run_config.profile_name}': "
                           f"Test Mode is on")
            return False
        contact_templates = self._load_contact_templates(run_config.profile_name)
        if contact_templates:
            for company in companies:
                for key, text in contact_templates.items():
                    if not company.get(key):
                        company[key] = text
        else:
            logger.warning(
                f"No contact form templates found for '{run_config.profile_name}'"
                " — forms may not send correctly"
            )

        analyzer = self._make_analyzer()

        worker = ContactFormSender(
            companies=companies,
            campaign_dates=run_config.campaign_dates,
            db_manager=self._db,
            analyzer=analyzer,
            fast_mode=fast_mode,
            profile_name=run_config.profile_id,
            profile_sender=run_config.contact_forms_sender,
            terminlink=run_config.terminlink,
            form_subject=run_config.contact_forms_subject,
            request_timeout=run_config.contact_forms_timeout,
            delay_between_forms=run_config.contact_forms_delay,
        )

        pid = run_config.profile_id
        worker.progress.connect(
            lambda cur, tot, p=pid: self._on_forms_progress(p, cur, tot)
        )
        worker.status_update.connect(lambda msg, p=pid: self._on_forms_status(p, msg))
        worker.stats_update.connect(lambda stats, p=pid: self._on_forms_stats(p, stats))
        worker.form_sent.connect(lambda c, p=pid: self._on_forms_sent(p, c))
        worker.form_failed.connect(lambda c, e, p=pid: self._on_forms_failed(p, c, e))
        worker.form_skipped.connect(lambda c, r, p=pid: self._on_forms_skipped(p, c, r))
        worker.delay_started.connect(lambda s, p=pid: self._on_forms_delay(p, s))
        worker.rate_limit_started.connect(
            lambda s, p=pid: self._on_forms_rate_limit_started(p, s)
        )
        worker.rate_limit_ended.connect(lambda p=pid: self._on_forms_rate_limit_ended(p))
        worker.done.connect(lambda p=pid: self._on_forms_finished(p))
        # Safe disposal: hold the worker alive until its QThread truly stops
        # (built-in finished), independent of _on_forms_finished dropping the
        # registry session reference.
        wait_and_release(worker)

        session = CampaignSession(
            profile_id=run_config.profile_id,
            profile_name=run_config.profile_name,
            campaign_type="forms_send",
            worker=worker,
            total=len(companies),
            company_ids=frozenset(
                int(c["company_id"]) for c in companies if c.get("company_id")
            ),
        )
        self._registry.add_session(session)
        worker.start()
        return True

    # --- Forms worker signal handlers ---

    def _on_forms_progress(self, pid: str, cur: int, tot: int) -> None:
        self._registry.update_session(pid, current=cur, total=tot)
        self.forms_progress.emit(pid, cur, tot)

    def _on_forms_status(self, pid: str, msg: str) -> None:
        self._registry.update_session(pid, status_text=msg)
        self.forms_status.emit(pid, msg)

    def _on_forms_stats(self, pid: str, stats: dict) -> None:
        self.forms_stats_updated.emit(pid, stats)

    def _on_forms_sent(self, pid: str, company: dict) -> None:
        session = self._registry.get_session(pid)
        if session:
            self._registry.update_session(pid, sent=session.sent + 1)
        self.forms_sent.emit(pid, company)

    def _on_forms_failed(self, pid: str, company: dict, error: str) -> None:
        session = self._registry.get_session(pid)
        if session:
            self._registry.update_session(pid, failed=session.failed + 1)
        self.forms_failed.emit(pid, company, error)

    def _on_forms_skipped(self, pid: str, company: dict, reason: str) -> None:
        session = self._registry.get_session(pid)
        if session:
            self._registry.update_session(pid, skipped=session.skipped + 1)
        self.forms_skipped.emit(pid, company, reason)

    def _on_forms_delay(self, pid: str, secs: int) -> None:
        self._registry.update_session(
            pid, next_send_at=datetime.now() + timedelta(seconds=secs)
        )

    def _on_forms_rate_limit_started(self, pid: str, secs: int) -> None:
        self._registry.update_session(
            pid, rate_limit_until=datetime.now() + timedelta(seconds=secs)
        )

    def _on_forms_rate_limit_ended(self, pid: str) -> None:
        self._registry.update_session(pid, rate_limit_until=None)

    def _on_forms_finished(self, pid: str) -> None:
        self._registry.remove_session(pid)
        self.forms_finished.emit(pid)
