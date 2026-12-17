#!/usr/bin/env python3
"""DiscoveryWorker — QThread driving one AI market-research run.

Pipeline (one run = one product query):

  1. **Refine** — ask the model whether the query is specific enough. A vague
     query is bounced back to the UI as a question with suggestions; the model
     never silently reinterprets what the user typed.
  2. **Search** — one grounded model call returns ``{name, url}`` candidates.
     More than X are requested, because dead domains, aggregators and
     same-domain duplicates all eat into the list.
  3. **Filter** — normalise to registrable domains, drop denylisted portals,
     dedup, then probe every survivor over HTTP.
  4. **Top-up** — exactly one extra round when fewer than X survived, telling
     the model which domains are already taken.
  5. **Save** — insert new companies tagged ``source = 'discovery:<slug>'``,
     link the ones already present, and record every candidate (accepted and
     rejected alike) against the run.

Enrichment is deliberately NOT started here — the controller chains the
existing ``UnifiedEnrichmentWorker`` once this worker reports its company IDs.
"""
from __future__ import annotations

import logging
import math
import re
import unicodedata
from dataclasses import dataclass
from typing import TYPE_CHECKING, Optional

from PyQt6.QtCore import pyqtSignal

from discovery.candidate_filter import (
    STATUS_DEAD_URL,
    STATUS_EXISTING,
    STATUS_OVERFLOW,
    STATUS_SAVED,
    Candidate,
    FilterStats,
    check_liveness,
    prefilter,
)
from discovery.llm_client import DiscoveryLLMError, GeminiDiscoveryLLM, RefineResult
from shared.llm.errors import ErrorKind, LLMError, no_answer_now
from shared.llm.gate import Gate
from shared.llm.retry import LLMEvent
from workers.llm_status import discovery_stop_text, event_text
from workers.worker_base import WorkerBase

if TYPE_CHECKING:
    from shared.llm.client import LLMClient

logger = logging.getLogger(__name__)

# Ask for noticeably more than X: the model's list loses entries to dead
# domains, aggregators and same-domain duplicates. A flat multiplier alone is
# a guess, which is why a single top-up round backs it up.
_OVER_FETCH_FACTOR = 1.5
_OVER_FETCH_MIN_EXTRA = 5
# Upper bound on what a single grounded call is asked to produce; beyond this
# answer quality degrades faster than the list grows.
_MAX_CANDIDATES_PER_CALL = 120


@dataclass
class DiscoveryConfig:
    """Configuration for one discovery run.

    Attributes:
        query: Product query as typed by the user.
        count: X — how many suppliers the user wants. A ceiling, not a target.
        model: Gemini model for the discovery calls (config ``discovery.model``).
            Use a ``-latest`` alias: pinned versions get retired and then answer
            404 ("no longer available to new users").
        llm: The process-wide ``LLMClient`` (``make_llm``); discovery uses its
            Gemini entries in list order.
        profile_id: Active profile UUID, stored on the run for bookkeeping.
        refined_query: Pre-refined query. When set, the refinement step is
            skipped — this is how the UI resumes after the user answered a
            clarifying question.
        fetch_timeout: Per-URL timeout for the liveness check, in seconds.
        parallel_fetch: Concurrent liveness probes.
        llm_timeout: Per-call timeout for the model, in seconds. Grounded
            searches routinely take a minute or more.
        thinking_budget: Cap on the model's reasoning tokens. They are billed
            as output and measured ~5000 per grounded search — the largest
            single cost item. 0 leaves the model default alone.
    """

    query: str
    count: int
    model: str
    llm: LLMClient
    profile_id: Optional[str] = None
    refined_query: Optional[str] = None
    fetch_timeout: int = 15
    parallel_fetch: int = 8
    llm_timeout: int = 180
    thinking_budget: int = 512


def slugify(text: str, max_length: int = 40) -> str:
    """Turn a query into a short, stable slug for the ``source`` tag.

    Stable by construction: the same refined query always yields the same slug,
    so re-running a product search reuses one Source value instead of adding a
    new one to the campaign filter's dropdown on every run.

    Args:
        text: Refined query.
        max_length: Maximum slug length; truncation happens on a word boundary
            where possible.

    Returns:
        Lower-case ``a-z0-9-`` slug, or ``'query'`` when nothing survives.
    """
    normalized = unicodedata.normalize("NFKD", text or "")
    # German umlauts survive NFKD as base letter + combining mark; dropping the
    # marks gives ue -> u, which is close enough for a tag and keeps it ASCII.
    ascii_text = normalized.encode("ascii", "ignore").decode("ascii").lower()
    slug = re.sub(r"[^a-z0-9]+", "-", ascii_text).strip("-")
    if len(slug) > max_length:
        slug = slug[:max_length].rsplit("-", 1)[0] or slug[:max_length]
    return slug.strip("-") or "query"


def over_fetch_count(count: int) -> int:
    """Return how many candidates to request for a target of *count*.

    Args:
        count: X — the number of suppliers the user asked for.

    Returns:
        Requested candidate count, capped at :data:`_MAX_CANDIDATES_PER_CALL`.
    """
    padded = max(count + _OVER_FETCH_MIN_EXTRA, math.ceil(count * _OVER_FETCH_FACTOR))
    return min(padded, _MAX_CANDIDATES_PER_CALL)


class DiscoveryWorker(WorkerBase):
    """QThread that runs one discovery pipeline end to end.

    Signals:
        log_line(str): Human-readable progress line for the UI log.
        phase_changed(str): Current pipeline phase key (``refine``, ``search``,
            ``fetch``, ``topup``, ``save``).
        progress(int, int): ``(done, total)`` during the liveness check.
        needs_refinement(str, list): The query was too broad — carries the
            model's question and its suggested queries. The run ends here; the
            UI restarts it with ``refined_query`` set.
        finished_stats(dict): Terminal result on every exit path. Keys:
            ``status``, ``run_id``, ``source_tag``, ``refined_query``,
            ``company_ids``, ``saved``, ``existing``, ``rejected``,
            ``requested``, ``error``. Deliberately not named ``finished`` —
            that would shadow ``QThread.finished``.
    """

    log_line = pyqtSignal(str)
    phase_changed = pyqtSignal(str)
    progress = pyqtSignal(int, int)
    needs_refinement = pyqtSignal(str, list)
    finished_stats = pyqtSignal(dict)

    def __init__(self, config: DiscoveryConfig, db_manager) -> None:
        """Initialise the worker.

        Args:
            config: Run configuration.
            db_manager: Connected manager, used only to derive a thread-private
                connection inside :meth:`run`.
        """
        super().__init__()
        self._config = config
        self._shared_db = db_manager
        self._run_id = 0

    # ------------------------------------------------------------------
    # QThread entry point
    # ------------------------------------------------------------------

    def run(self) -> None:
        """Execute the pipeline, guaranteeing exactly one terminal signal.

        Either ``needs_refinement`` (the query was bounced back) or
        ``finished_stats`` is emitted on every exit path, so the UI can never
        be left stuck in the running state.
        """
        stats = {
            "status": "failed",
            "run_id": 0,
            "source_tag": "",
            "refined_query": self._config.refined_query or self._config.query,
            "company_ids": [],
            "saved": 0,
            "existing": 0,
            "rejected": 0,
            "requested": self._config.count,
            "error": "",
        }
        own_db = None
        bounced = False

        try:
            llm = GeminiDiscoveryLLM(
                self._config.llm,
                self._config.model,
                gate=Gate(lambda: self.is_stopped),
                on_event=self._on_llm_event,
                timeout=self._config.llm_timeout,
                thinking_budget=self._config.thinking_budget,
            )

            refined = self._refine(llm)
            if refined is None:
                bounced = True
                return
            stats["refined_query"] = refined

            db, own_db = WorkerBase.open_dedicated_db(self._shared_db)
            source_tag = f"discovery:{slugify(refined)}"
            stats["source_tag"] = source_tag

            self._run_id = db.discovery.create_discovery_run(
                query=self._config.query,
                source_tag=source_tag,
                requested_count=self._config.count,
                model=self._config.model,
                profile_id=self._config.profile_id,
                refined_query=refined,
            )
            stats["run_id"] = self._run_id
            if not self._run_id:
                raise RuntimeError("could not create the discovery run record")

            candidates, filter_stats = self._collect_candidates(llm, refined)
            if self.is_stopped:
                stats["status"] = "stopped"

            accepted, rejected = self._partition(candidates)
            self._save(db, accepted, rejected, source_tag, stats)

            stats["rejected"] = len(rejected)
            if stats["status"] != "stopped":
                stats["status"] = "done"
            self._report(filter_stats, stats)

            db.discovery.finish_discovery_run(self._run_id, stats["status"], {
                "refined_query": refined,
                "candidates_returned": len(candidates),
                "saved_count": stats["saved"],
                "existing_count": stats["existing"],
                "rejected_count": stats["rejected"],
                "tokens_in": llm.usage.tokens_in,
                "tokens_out": llm.usage.tokens_out,
                "llm_calls": llm.usage.calls,
            })
            # Grounding on Gemini 3 models is billed per executed search query,
            # not per call, so that count belongs in the cost line too.
            self.log_line.emit(
                f"💰 {llm.usage.calls} model call(s), "
                f"{llm.usage.tokens_in} in / {llm.usage.tokens_out} out "
                f"+ {llm.usage.tokens_thinking} reasoning tokens"
            )

        except LLMError as exc:
            # GeminiDiscoveryLLM lets only "no answer now" and Stop through.
            self._stopped_for_the_ai(exc, own_db, stats)
        except DiscoveryLLMError as exc:
            stats["error"] = str(exc)
            logger.error(f"Discovery run failed: {exc}")
            self.log_line.emit(f"❌ {exc}")
            self._fail_run(own_db, stats)
        except Exception as exc:
            stats["error"] = f"{type(exc).__name__}: {exc}"
            logger.exception(f"Discovery run crashed: {exc}")
            self.log_line.emit(f"❌ Discovery crashed: {exc}")
            self._fail_run(own_db, stats)
        finally:
            if own_db is not None:
                own_db.disconnect()
            if not bounced:
                self.finished_stats.emit(stats)

    # ------------------------------------------------------------------
    # Phases
    # ------------------------------------------------------------------

    def _refine(self, llm: GeminiDiscoveryLLM) -> Optional[str]:
        """Run the refinement preflight.

        Args:
            llm: Configured client.

        Returns:
            The query to search with, or None when the run was bounced back to
            the user (``needs_refinement`` has been emitted).
        """
        if self._config.refined_query:
            return self._config.refined_query

        self.phase_changed.emit("refine")
        self.log_line.emit(f"🔍 Checking the query: “{self._config.query}”")
        result: RefineResult = llm.refine_query(self._config.query)

        if not result.ok:
            self.log_line.emit(f"❓ {result.question}")
            self.needs_refinement.emit(result.question, result.suggestions)
            return None

        if result.query != self._config.query:
            self.log_line.emit(f"✏️ Refined to: “{result.query}”")
        return result.query

    def _collect_candidates(
        self, llm: GeminiDiscoveryLLM, query: str
    ) -> tuple[list[Candidate], FilterStats]:
        """Search, filter, and top up once if the batch came out short.

        Args:
            llm: Configured client.
            query: Refined query.

        Returns:
            Tuple of all candidates seen (accepted and rejected) and the
            aggregate filter counters.
        """
        target = self._config.count
        filter_stats = FilterStats()
        seen_domains: set[str] = set()
        all_candidates: list[Candidate] = []

        requested = over_fetch_count(target)
        self.phase_changed.emit("search")
        self.log_line.emit(
            f"🌐 Searching the web for up to {requested} candidates "
            f"(target: {target})…"
        )
        raw = llm.search_suppliers(query, requested)
        self.log_line.emit(f"   model returned {len(raw)} candidate(s)")
        if not llm.last_grounded:
            self.log_line.emit(
                "   ⚠️ no web search was run — this answer comes from the "
                "model's training data and may be out of date"
            )
        all_candidates += self._filter_batch(raw, seen_domains, filter_stats)

        alive = self._alive(all_candidates)
        if len(alive) < target and not self.is_stopped:
            self._maybe_top_up(
                llm, query, target, len(raw), requested,
                alive, seen_domains, filter_stats, all_candidates,
            )

        return all_candidates, filter_stats

    def _maybe_top_up(
        self,
        llm: GeminiDiscoveryLLM,
        query: str,
        target: int,
        returned: int,
        requested: int,
        alive: list[Candidate],
        seen_domains: set[str],
        filter_stats: FilterStats,
        all_candidates: list[Candidate],
    ) -> None:
        """Run one extra search round — but only when it can actually help.

        The batch can come out short for two very different reasons, and only
        one of them is worth another call:

        * **Filtering was the bottleneck** — the model returned about as many
          as it was asked for, and dead domains, aggregators and duplicates ate
          into them. Another round finds more real suppliers.
        * **The market was the bottleneck** — the model returned well under
          what it was asked for, because that is all there is. Germany has
          exactly four mobile network operators; asking for "one more" then
          pressures the model into inventing a fifth, which is the precise
          failure this module is built to avoid.

        Args:
            llm: Configured client.
            query: Refined query.
            target: X.
            returned: How many candidates the first round produced.
            requested: How many the first round asked for.
            alive: Candidates that survived so far.
            seen_domains: Domains already seen; updated in place.
            filter_stats: Counters, updated in place.
            all_candidates: Full candidate list, extended in place.
        """
        # Well under what we asked for means the model hit the market's ceiling,
        # not ours.
        if returned < requested * 0.75:
            self.log_line.emit(
                f"ℹ️ Model returned {returned} of {requested} requested — the "
                f"market appears to hold fewer suppliers, so no top-up round "
                f"(padding it would invite invented companies)"
            )
            return

        missing = target - len(alive)
        self.phase_changed.emit("topup")
        self.log_line.emit(
            f"➕ {len(alive)}/{target} after filtering — one top-up round "
            f"for {missing} more"
        )
        try:
            raw = llm.search_suppliers(
                query,
                over_fetch_count(missing),
                exclude_domains=[c.domain for c in alive],
            )
            self.log_line.emit(f"   model returned {len(raw)} candidate(s)")
            all_candidates += self._filter_batch(raw, seen_domains, filter_stats)
        except DiscoveryLLMError as exc:
            # A failed top-up must not throw away round one.
            self.log_line.emit(f"⚠️ Top-up round failed ({exc}) — keeping what we have")

    def _filter_batch(
        self, raw: list[dict], seen_domains: set[str], filter_stats: FilterStats
    ) -> list[Candidate]:
        """Prefilter one model batch and probe the survivors.

        Args:
            raw: ``{name, url}`` dicts from the model.
            seen_domains: Domains already seen in this run; updated in place.
            filter_stats: Counters, updated in place.

        Returns:
            All candidates from this batch, each carrying its final status.
        """
        candidates = prefilter(raw, seen_domains, filter_stats)
        pending = [c for c in candidates if c.status == STATUS_SAVED]
        if pending:
            self.phase_changed.emit("fetch")
            self.log_line.emit(f"🔗 Checking {len(pending)} URL(s)…")
            check_liveness(
                candidates,
                filter_stats,
                timeout=self._config.fetch_timeout,
                parallel=self._config.parallel_fetch,
                is_stopped=lambda: self.is_stopped,
                on_progress=lambda done, total: self.progress.emit(done, total),
            )
        return candidates

    @staticmethod
    def _alive(candidates: list[Candidate]) -> list[Candidate]:
        """Return the candidates that survived every filter."""
        return [c for c in candidates if c.status == STATUS_SAVED]

    def _partition(
        self, candidates: list[Candidate]
    ) -> tuple[list[Candidate], list[Candidate]]:
        """Split candidates into the accepted batch (capped at X) and the rest.

        Args:
            candidates: All candidates seen during the run.

        Returns:
            Tuple ``(accepted, rejected)``. Survivors beyond X are marked as
            duplicates of the batch cap rather than silently dropped, so the
            review list explains where every candidate went.
        """
        alive = self._alive(candidates)
        accepted = alive[:self._config.count]
        # Identity, not equality: Candidate is a plain dataclass, so two
        # distinct entries with the same field values would compare equal.
        accepted_ids = {id(c) for c in accepted}
        overflow_ids = {id(c) for c in alive[self._config.count:]}

        rejected = []
        for candidate in candidates:
            if id(candidate) in accepted_ids:
                continue
            if id(candidate) in overflow_ids:
                candidate.status = STATUS_OVERFLOW
                candidate.reject_reason = "beyond the requested count"
            rejected.append(candidate)
        return accepted, rejected

    def _save(
        self,
        db,
        accepted: list[Candidate],
        rejected: list[Candidate],
        source_tag: str,
        stats: dict,
    ) -> None:
        """Write companies and candidate rows for this run.

        Domains already present in ``companies`` are linked rather than
        inserted, so discovery never creates a second row for a company the
        database already knows — and never overwrites its existing ``source``.

        Args:
            db: Thread-private DB manager.
            accepted: Candidates to store as companies.
            rejected: Candidates recorded for the audit trail only.
            source_tag: ``companies.source`` value for new rows.
            stats: Run stats, updated in place.
        """
        self.phase_changed.emit("save")
        existing = db.companies.find_companies_by_domains([c.domain for c in accepted])

        company_ids: list[int] = []
        for candidate in accepted:
            known_id = existing.get(candidate.domain)
            if known_id:
                candidate.company_id = known_id
                candidate.status = STATUS_EXISTING
                candidate.reject_reason = "already in the database"
                stats["existing"] += 1
            else:
                new_id = db.discovery.insert_discovery_company(
                    name=candidate.name,
                    website=candidate.canonical_url,
                    source_tag=source_tag,
                )
                if not new_id:
                    candidate.status = STATUS_DEAD_URL
                    candidate.reject_reason = "database insert failed"
                    continue
                candidate.company_id = new_id
                stats["saved"] += 1
            company_ids.append(candidate.company_id)

        for candidate in accepted + rejected:
            db.discovery.save_discovery_candidate(self._run_id, candidate.to_row())

        stats["company_ids"] = company_ids

    # ------------------------------------------------------------------
    # Reporting
    # ------------------------------------------------------------------

    def _report(self, filter_stats: FilterStats, stats: dict) -> None:
        """Emit the closing summary lines.

        Args:
            filter_stats: Counters from the filtering passes.
            stats: Run stats.
        """
        target = self._config.count
        found = stats["saved"] + stats["existing"]
        self.log_line.emit(
            f"\n✅ {found}/{target} supplier(s): "
            f"{stats['saved']} new, {stats['existing']} already in the DB"
        )
        self.log_line.emit(
            f"   filtered out — {filter_stats.denylisted} aggregator(s), "
            f"{filter_stats.duplicates} duplicate(s), "
            f"{filter_stats.dead} dead URL(s), "
            f"{filter_stats.unparsable} unusable entr(ies)"
        )
        if found < target:
            self.log_line.emit(
                f"ℹ️ Fewer than {target} — the niche may simply hold fewer "
                f"suppliers. This is a normal result, not an error."
            )

    def _on_llm_event(self, event: LLMEvent) -> None:
        """Show the LLM client's failovers and waits in the run's log."""
        self.log_line.emit(event_text(event))

    def _stopped_for_the_ai(self, exc: LLMError, own_db, stats: dict) -> None:
        """End the run because no Gemini entry can answer, or on Stop in an AI wait.

        Args:
            exc: ``AllEntriesOut``, a ``STALLED`` or a ``STOPPED`` error.
            own_db: The thread-private manager, or None when it never opened.
            stats: Run stats; ``status`` and ``error`` are set here.
        """
        text = (discovery_stop_text(exc)
                if no_answer_now(exc) or exc.kind is ErrorKind.SEARCH_QUOTA else exc.db_message)
        logger.warning(f"Discovery ended without an AI answer: {exc.db_message}")
        if exc.kind is ErrorKind.STOPPED:
            stats["status"] = "stopped"
            self.log_line.emit(f"⏹ {text}")
            self._finish_stopped(own_db)
            return
        stats["error"] = text
        self._fail_run(own_db, stats)

    def _finish_stopped(self, own_db) -> None:
        """Mark the run as stopped in the DB, when one was already created."""
        if own_db is None or not self._run_id:
            return
        try:
            own_db.discovery.finish_discovery_run(self._run_id, "stopped", {})
        except Exception as exc:
            logger.warning(f"Could not mark discovery run #{self._run_id} stopped: {exc}")

    def _fail_run(self, own_db, stats: dict) -> None:
        """Mark the run as failed in the DB, when one was already created.

        Args:
            own_db: The thread-private manager, or None when it never opened.
            stats: Run stats carrying the error message.
        """
        if own_db is None or not self._run_id:
            return
        try:
            own_db.discovery.finish_discovery_run(
                self._run_id, "failed", {"error_message": stats["error"]}
            )
        except Exception as exc:
            logger.warning(f"Could not mark discovery run #{self._run_id} failed: {exc}")
