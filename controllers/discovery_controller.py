#!/usr/bin/env python3
"""DiscoveryController — orchestrates one discovery run and its enrichment.

Owns the two workers a run needs and the order they run in:

    DiscoveryWorker  →  UnifiedEnrichmentWorker (scoped to the new company IDs)

The UI talks only to this controller, so the tab never has to know that the
enrichment step is a separate worker with its own lifecycle, or that a run may
bounce back for query refinement before it starts.

Review actions (approve / exclude / delete) and the campaign hand-off also live
here — they are DB operations, not UI state.
"""
from __future__ import annotations

import logging
from typing import Optional

from PyQt6.QtCore import pyqtSignal

from controllers.base_controller import BaseController
from discovery.candidate_filter import REJECTED_STATUSES
from shared.i18n_keys import K
from shared.llm.client import make_llm
from workers.discovery_worker import DiscoveryConfig, DiscoveryWorker
from workers.llm_status import needs_gemini_text
from workers.unified_enrichment_worker import (
    UnifiedEnrichmentConfig,
    UnifiedEnrichmentWorker,
)
from workers.worker_base import wait_and_release

logger = logging.getLogger(__name__)


class DiscoveryController(BaseController):
    """Drives discovery runs and exposes their results to the UI.

    Signals:
        log_line(str): Progress line from either worker.
        phase_changed(str): Pipeline phase key, plus ``enrich`` and ``idle``.
        progress(int, int): ``(done, total)`` for the current phase.
        needs_refinement(str, list): The query was too broad; carries the
            model's question and suggested queries.
        run_finished(dict): Discovery finished; enrichment may still follow.
        enrichment_finished(dict): Enrichment finished — the review list is
            now showing final data.
        busy_changed(bool): True while any worker of this controller runs.
    """

    log_line = pyqtSignal(str)
    phase_changed = pyqtSignal(str)
    progress = pyqtSignal(int, int)
    needs_refinement = pyqtSignal(str, list)
    run_finished = pyqtSignal(dict)
    enrichment_finished = pyqtSignal(dict)
    busy_changed = pyqtSignal(bool)

    def __init__(self, db_manager, config) -> None:
        """Initialise the controller.

        Args:
            db_manager: Connected DB manager (PostgreSQL — discovery is a
                PostgreSQL-only feature).
            config: Application ConfigManager instance.
        """
        super().__init__(db_manager, config)
        self._worker: Optional[DiscoveryWorker] = None
        self._enricher: Optional[UnifiedEnrichmentWorker] = None
        self._current_run_id = 0
        self._auto_enrich = True

    # ------------------------------------------------------------------
    # State
    # ------------------------------------------------------------------

    @property
    def is_busy(self) -> bool:
        """True while a discovery or enrichment worker of this run is active."""
        return self._worker is not None or self._enricher is not None

    @property
    def current_run_id(self) -> int:
        """ID of the run started most recently, 0 when none ran yet."""
        return self._current_run_id

    def set_db(self, db_manager) -> None:
        """Swap the DB manager after a reconnect.

        Args:
            db_manager: New connected manager.
        """
        self.db = db_manager

    # ------------------------------------------------------------------
    # Run lifecycle
    # ------------------------------------------------------------------

    def start_run(
        self,
        query: str,
        count: int,
        profile_id: Optional[str] = None,
        refined_query: Optional[str] = None,
        auto_enrich: bool = True,
    ) -> bool:
        """Start a discovery run.

        Args:
            query: Product query as typed by the user.
            count: X — how many suppliers to find (a ceiling).
            profile_id: Active profile UUID, stored on the run.
            refined_query: Pre-refined query; set when resuming after the user
                answered a clarifying question, which skips the refine step.
            auto_enrich: Chain the unified enrichment pipeline when the run
                produced companies.

        Returns:
            True when the worker started, False when it could not (already
            busy, or no Gemini entry in the AI list).
        """
        if self.is_busy:
            self.log_line.emit("⚠️ A discovery run is already active.")
            return False

        discovery = self.config.settings.discovery
        llm = make_llm(self.config.settings)
        if llm.entries.first({"gemini"}) is None:
            self.error_occurred.emit(needs_gemini_text(K.common.ai_task_discovery))
            return False
        # A key or model fixed since the last run is tried again.
        llm.entries.reprobe()

        self._auto_enrich = auto_enrich
        worker_config = DiscoveryConfig(
            query=query.strip(),
            count=int(count),
            model=discovery.model,
            llm=llm,
            profile_id=profile_id,
            refined_query=refined_query,
            fetch_timeout=discovery.fetch_timeout,
            parallel_fetch=discovery.parallel_fetch,
            llm_timeout=discovery.llm_timeout,
            thinking_budget=discovery.thinking_budget,
        )

        self._worker = DiscoveryWorker(worker_config, self.db)
        self._worker.log_line.connect(self.log_line)
        self._worker.phase_changed.connect(self.phase_changed)
        self._worker.progress.connect(self.progress)
        self._worker.needs_refinement.connect(self._on_needs_refinement)
        self._worker.finished_stats.connect(self._on_discovery_finished)
        wait_and_release(self._worker, on_released=self._release_worker)

        self.busy_changed.emit(True)
        self._worker.start()
        return True

    def stop(self) -> None:
        """Ask the active worker to stop after its current step."""
        if self._worker is not None:
            self._worker.stop()
            self.log_line.emit("⏹ Stopping after the current step…")
        if self._enricher is not None:
            self._enricher.stop()

    def _release_worker(self) -> None:
        """Drop the discovery worker reference once its thread has stopped."""
        self._worker = None
        if self._enricher is None:
            self.busy_changed.emit(False)
            self.phase_changed.emit("idle")

    def _release_enricher(self) -> None:
        """Drop the enrichment worker reference once its thread has stopped."""
        self._enricher = None
        if self._worker is None:
            self.busy_changed.emit(False)
            self.phase_changed.emit("idle")

    # ------------------------------------------------------------------
    # Worker callbacks
    # ------------------------------------------------------------------

    def _on_needs_refinement(self, question: str, suggestions: list) -> None:
        """[Signal: DiscoveryWorker.needs_refinement] Forward to the UI.

        Args:
            question: Clarifying question from the model.
            suggestions: Ready-to-use refined queries.
        """
        self.needs_refinement.emit(question, list(suggestions))

    def _on_discovery_finished(self, stats: dict) -> None:
        """[Signal: DiscoveryWorker.finished_stats] Publish results, then enrich.

        Args:
            stats: Terminal stats dict from the worker.
        """
        self._current_run_id = int(stats.get("run_id") or 0)
        self.run_finished.emit(stats)

        company_ids = stats.get("company_ids") or []
        if not self._auto_enrich or stats.get("status") != "done" or not company_ids:
            return
        self._start_enrichment(company_ids)

    def _start_enrichment(self, company_ids: list) -> None:
        """Run the existing unified enrichment pipeline over exactly *company_ids*.

        Args:
            company_ids: Companies produced by the discovery run.
        """
        settings = self.config.settings
        enrich_config = UnifiedEnrichmentConfig(
            limit=0,
            filter_ids=list(company_ids),
            llm=make_llm(settings),
            parallel_workers=settings.discovery.enrich_parallel,
            # Freshly inserted rows have never been checked, but an existing
            # company matched by domain may have been — force it through so the
            # review list shows current data for every row in the batch.
            recheck_days=0,
        )

        self.phase_changed.emit("enrich")
        self.log_line.emit(f"\n🧪 Enriching {len(company_ids)} company(ies)…")

        self._enricher = UnifiedEnrichmentWorker(enrich_config, self.db)
        self._enricher.log_line.connect(self.log_line)
        self._enricher.progress.connect(self.progress)
        self._enricher.finished_stats.connect(self.enrichment_finished)
        wait_and_release(self._enricher, on_released=self._release_enricher)

        self.busy_changed.emit(True)
        self._enricher.start()

    # ------------------------------------------------------------------
    # Review
    # ------------------------------------------------------------------

    def get_runs(self, limit: int = 50) -> list[dict]:
        """Return recent runs for the run selector.

        Args:
            limit: Max rows.

        Returns:
            Run dicts, newest first; empty on error.
        """
        try:
            return self.db.discovery.get_discovery_runs(limit=limit)
        except Exception as exc:
            self.handle_error(exc, "Could not load discovery runs")
            return []

    def get_candidates(self, run_id: int) -> list[dict]:
        """Return a run's candidates joined with their current company data.

        Args:
            run_id: Run to read.

        Returns:
            Candidate dicts; empty on error.
        """
        try:
            return self.db.discovery.get_discovery_candidates(run_id)
        except Exception as exc:
            self.handle_error(exc, f"Could not load candidates of run #{run_id}")
            return []

    def set_approved(self, candidate_ids: list, approved: bool) -> int:
        """Toggle the review flag on a set of candidates.

        Args:
            candidate_ids: Candidate row IDs.
            approved: New flag value.

        Returns:
            Number of rows updated.
        """
        try:
            return self.db.discovery.set_discovery_candidates_approved(candidate_ids, approved)
        except Exception as exc:
            self.handle_error(exc, "Could not update the review flag")
            return 0

    @staticmethod
    def is_junk(candidate: dict) -> bool:
        """Return True when a candidate is safe to delete outright.

        Two cases qualify: the pipeline already rejected it (dead URL,
        aggregator, duplicate), or enrichment came back completely empty — no
        email, no CEO, no industry and no contact form — which in practice
        means the page carries no company behind it. A company reachable only
        through a contact form is still reachable, so it is not junk.

        Args:
            candidate: Row from :meth:`get_candidates`.
        """
        if candidate.get("status") in REJECTED_STATUSES:
            return True
        if candidate.get("junk_website"):
            return True
        if not candidate.get("company_id"):
            return False
        return not any((
            candidate.get("email"),
            candidate.get("ceo_name"),
            candidate.get("industry_ai_category"),
            candidate.get("form_status"),
        ))

    def delete_candidates(self, candidate_ids: list) -> dict:
        """Delete the company rows behind the given candidates.

        The DB layer refuses rows that are not discovery-owned or that already
        carry send history, so a contacted company can never be removed here.

        Args:
            candidate_ids: Candidate row IDs.

        Returns:
            ``{'deleted': int, 'kept': int, 'error': int}``.
        """
        result = {"deleted": 0, "kept": 0, "error": 0}
        for candidate_id in candidate_ids:
            try:
                outcome = self.db.discovery.delete_discovery_company(candidate_id)
            except Exception as exc:
                self.handle_error(exc, f"Could not delete candidate #{candidate_id}")
                outcome = "error"
            result[outcome] = result.get(outcome, 0) + 1
        return result

    def approved_company_ids(self, run_id: int) -> list[int]:
        """Return the company IDs a run hands over to the campaign.

        Args:
            run_id: Run to read.

        Returns:
            Company IDs of approved candidates that actually have a company row.
        """
        return [
            int(c["company_id"])
            for c in self.get_candidates(run_id)
            if c.get("approved") and c.get("company_id")
        ]
