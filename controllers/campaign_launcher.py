#!/usr/bin/env python3
"""CampaignLauncher — async, queue-aware entry point for email campaigns.

It removes the three points where parallel campaigns would otherwise run
one after another:

1. One entry point for BOTH the manual Start button and the scheduler's
   ``campaign_due`` path — launching is decoupled from the "active profile"
   UI concept, so campaigns for different profiles run side by side.
2. Content preparation (template rendering for hundreds of companies) runs
   in a background QThread; the GUI thread only creates the worker after
   the content is ready. During prep the profile counts as busy.
3. A scheduled campaign that becomes due while its profile is busy is
   queued (FIFO per profile) and re-driven the moment the profile's session
   ends — instead of being silently skipped and retried by the 60 s poll.

The launcher owns no campaign bookkeeping: MainWindow reacts to
``email_started`` / ``email_failed`` (scheduled-campaign status, UI state)
and ``scheduled_ready`` (re-enter the normal due path for a queued id).
"""

from __future__ import annotations

import logging

from PyQt6.QtCore import QObject, QThread, pyqtSignal

from workers.worker_base import wait_and_release

logger = logging.getLogger(__name__)


class _PrepWorker(QThread):
    """Runs CampaignOrchestrator.prepare_email_content off the GUI thread."""

    done = pyqtSignal(object)   # prepared: list[dict]
    failed = pyqtSignal(str)    # error text

    def __init__(self, orchestrator, run_config, companies, parent=None) -> None:
        super().__init__(parent)
        self._orchestrator = orchestrator
        self._run_config = run_config
        self._companies = companies

    def run(self) -> None:
        try:
            prepared = self._orchestrator.prepare_email_content(
                self._run_config, self._companies
            )
            self.done.emit(prepared)
        except Exception as exc:
            logger.error(f"Campaign content preparation failed: {exc}", exc_info=True)
            self.failed.emit(str(exc))


class CampaignLauncher(QObject):
    """Starts email campaigns asynchronously with a per-profile queue.

    Signals (all emitted on the GUI thread):
        email_started(profile_id, scheduled_campaign_id or None):
            Worker is created, registered and running.
        email_failed(profile_id, scheduled_campaign_id or None, error):
            Preparation or worker start failed; profile is free again.
        scheduled_ready(campaign_id):
            A queued scheduled campaign's profile became free — the receiver
            should re-run the normal due path (which re-validates status and
            time window before actually starting).
        queue_changed():
            The per-profile queue gained or lost an entry — UI (queued cards,
            scheduled tab statuses) should re-render.
    """

    email_started = pyqtSignal(str, object)
    email_failed = pyqtSignal(str, object, str)
    scheduled_ready = pyqtSignal(int)
    queue_changed = pyqtSignal()

    def __init__(self, orchestrator, registry, parent: QObject | None = None) -> None:
        """
        Args:
            orchestrator: CampaignOrchestrator (prepare_email_content +
                launch_email_prepared are used).
            registry: Shared CampaignRegistry; ``session_removed`` drives the
                queue drain.
            parent: Optional Qt parent.
        """
        super().__init__(parent)
        self._orchestrator = orchestrator
        self._registry = registry
        # profile_id → running _PrepWorker (profile counts busy during prep)
        self._preparing: dict[str, _PrepWorker] = {}
        # profile_id → FIFO of queued scheduled campaign ids
        self._queued: dict[str, list[int]] = {}
        registry.session_removed.connect(self._on_session_removed)

    # ------------------------------------------------------------------
    # Queries
    # ------------------------------------------------------------------

    def is_preparing(self) -> bool:
        """True while any campaign is being prepared (before its session starts)."""
        return bool(self._preparing)

    def is_profile_busy(self, profile_id: str) -> bool:
        """True while the profile has an active session OR a prep in flight."""
        return (
            profile_id in self._preparing
            or self._registry.is_profile_running(profile_id)
        )

    def queued_campaign_ids(self) -> list[int]:
        """All scheduled campaign ids currently waiting for a free profile."""
        return [cid for ids in self._queued.values() for cid in ids]

    # ------------------------------------------------------------------
    # Launching
    # ------------------------------------------------------------------

    def launch_email(
        self,
        run_config,
        companies: list[dict],
        scheduled_campaign_id: int | None = None,
    ) -> bool:
        """Start async preparation for an email campaign.

        Args:
            run_config: Frozen CampaignRunConfig (profile_id is read from it).
            companies: Raw company dicts.
            scheduled_campaign_id: DB id when driven by the scheduler.

        Returns:
            True when preparation started; False when the profile is busy
            (caller decides: dialog for manual starts, queue for scheduled).
        """
        pid = run_config.profile_id
        if self.is_profile_busy(pid):
            return False

        worker = _PrepWorker(self._orchestrator, run_config, companies)
        worker.done.connect(
            lambda prepared, p=pid, rc=run_config, sc=scheduled_campaign_id:
            self._on_prep_done(p, rc, prepared, sc)
        )
        worker.failed.connect(
            lambda msg, p=pid, sc=scheduled_campaign_id:
            self._on_prep_failed(p, sc, msg)
        )
        wait_and_release(worker)
        self._preparing[pid] = worker
        worker.start()
        logger.info(
            f"Campaign prep started for profile '{run_config.profile_name}' "
            f"({len(companies)} companies, scheduled_id={scheduled_campaign_id})"
        )
        return True

    def queue_scheduled(self, profile_id: str, campaign_id: int) -> None:
        """Remember a due scheduled campaign whose profile is busy (dedup)."""
        ids = self._queued.setdefault(profile_id, [])
        if campaign_id not in ids:
            ids.append(campaign_id)
            logger.info(
                f"Scheduled campaign #{campaign_id} queued behind the active "
                f"campaign of profile {profile_id}"
            )
            self.queue_changed.emit()

    def drop_queued(self, campaign_id: int) -> None:
        """Remove a campaign from the queue (cancelled/missed elsewhere)."""
        for ids in self._queued.values():
            if campaign_id in ids:
                ids.remove(campaign_id)
                self.queue_changed.emit()

    # ------------------------------------------------------------------
    # Internal slots (GUI thread)
    # ------------------------------------------------------------------

    def _on_prep_done(self, pid: str, run_config, prepared, sc_id) -> None:
        self._preparing.pop(pid, None)
        try:
            self._orchestrator.launch_email_prepared(run_config, prepared, sc_id)
        except Exception as exc:
            logger.error(f"Worker start failed for profile {pid}: {exc}", exc_info=True)
            self.email_failed.emit(pid, sc_id, str(exc))
            return
        self.email_started.emit(pid, sc_id)

    def _on_prep_failed(self, pid: str, sc_id, message: str) -> None:
        self._preparing.pop(pid, None)
        self.email_failed.emit(pid, sc_id, message)

    def _on_session_removed(self, profile_id: str) -> None:
        """Profile became free — hand the next queued campaign back to the
        due path. Re-validation (pending status, time window) happens there."""
        ids = self._queued.get(profile_id)
        if not ids:
            return
        campaign_id = ids.pop(0)
        if not ids:
            self._queued.pop(profile_id, None)
        logger.info(
            f"Profile {profile_id} free — dequeuing scheduled campaign #{campaign_id}"
        )
        self.queue_changed.emit()
        self.scheduled_ready.emit(campaign_id)
