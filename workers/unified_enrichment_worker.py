#!/usr/bin/env python3
"""UnifiedEnrichmentWorker — single-pass enrichment pipeline per company.

Fetches each company's homepage once, then impressum page once, then contact
form page once — using at most 2 Gemini calls total:

  Homepage (1 HTTP, 1 Gemini):
    • homepage_analyzer.txt  → impressum_url, contact_form_url,
                               industry_category, industry_subcategory
      When the heuristic link finder already resolved both URLs, a lean
      prompt (no link dump) is sent and only the industry fields are used.

  Impressum + contact form pages (2 HTTP, 1 Gemini):
    • impressum_contact_analyzer.txt → CEO/email/address + form structure
      in a single combined call when both pages were fetched; falls back to
      impressum_analyzer.txt / contact_analyze_form.txt when only one exists.

Total: up to 3 HTTP requests, 1–2 Gemini calls per company.

Companies are processed concurrently by a thread pool
(``UnifiedEnrichmentConfig.parallel_workers``); all DB writes stay on the
worker QThread — pool threads only do network I/O and AI calls.

Every AI call goes through the process-wide LLM client
(``UnifiedEnrichmentConfig.llm``) with the run's Stop, as a JSON answer. When
no AI entry can answer, the run ends with a German text and the firms not
reached are neither written nor stamped as checked.
"""
from __future__ import annotations

import logging
import time
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Optional

from PyQt6.QtCore import QThread, pyqtSignal

# Shared, Qt-free enrichment helpers (also used by the batch worker).
from enrichment.redirect_cache import RedirectCache as _RedirectCache
from enrichment.company_name import (
    NameDecision,
    decide_company_name,
    parse_name_candidate,
    website_variants,
)
from enrichment.result_mapping import (
    form_to_payload,
    impressum_to_result,
    parse_json,
)
from enrichment.page_distill import (
    condense_impressum_text,
    extract_form_essentials,
    extract_homepage_essentials,
    find_links_heuristic,
)
from shared.concurrency import iter_completed_windowed
from shared.llm.errors import ErrorKind, LLMError, no_answer_now
from shared.llm.gate import Gate
from shared.llm.pii import Policy, restore_exact
from shared.llm.retry import LLMEvent
from shared.org_key import same_site
from shared.i18n import tr
from shared.i18n_keys import K
from workers.llm_status import enrichment_stop_text, event_text
# Re-exported for backward compat (batch worker + tests import these from here).
from enrichment.redirect_cache import RedirectCache  # noqa: F401
from enrichment.result_mapping import normalize_country_code  # noqa: F401

if TYPE_CHECKING:
    from shared.llm.client import LLMClient

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Config dataclass
# ---------------------------------------------------------------------------

@dataclass
class UnifiedEnrichmentConfig:
    """Configuration for a unified enrichment run.

    Attributes:
        limit: Max unique websites to process (0 = all).
        dry_run: If True, analyse but do not write to the database.
        overwrite: If True, include companies that already have all fields.
        filter_countries: LIKE patterns for country, OR-ed (e.g. ['DE']).
        filter_industries: LIKE patterns for industry, OR-ed (e.g. ['%test%']).
        llm: The process-wide ``shared.llm.client.LLMClient`` (``make_llm``);
            every AI call goes through it. The night batch takes its Gemini
            entries (keys and model) from it.
        forms_delay: Seconds to sleep between companies (sequential mode only;
            ignored when parallel_workers > 1 — the entries' RPM cap throttles).
        confidence_threshold: Minimum CEO extraction confidence to save.
        parallel_workers: Companies analysed concurrently (network + AI).
            DB writes always stay on the worker thread. 1 = sequential.
        recheck_days: Cooldown — skip companies whose website was already
            processed (unified_checked_at) within the last N days, so sites
            where CEO/email/industry simply don't exist stop burning tokens
            on every run. 0 = no cooldown. Ignored when overwrite=True.
        filter_ids: Restrict the run to these company IDs. Used by the
            discovery module to enrich exactly the batch it just imported.
            Empty list = no ID restriction.
        batch_chunk_requests: Night batch only — max requests per JSONL chunk
            (one batch job per chunk; keeps each job under the Batch API
            enqueued-tokens quota).
        batch_chunk_mb: Night batch only — max JSONL chunk size in MB.
    """

    limit: int = 0
    dry_run: bool = False
    overwrite: bool = False
    filter_countries: list = field(default_factory=list)
    filter_industries: list = field(default_factory=list)
    filter_sources: list = field(default_factory=list)
    filter_plz_list: list = field(default_factory=list)
    filter_ids: list = field(default_factory=list)
    llm: LLMClient | None = None
    forms_delay: int = 1
    confidence_threshold: float = 0.7
    parallel_workers: int = 8
    recheck_days: int = 120
    # One chunk = one batch job. Kept small because the Batch API caps the
    # tokens that may sit ENQUEUED at once (low on free/entry tiers): ~150
    # requests ≈ 0.5–0.8M tokens, comfortably under the limit. Earlier 1000-
    # request / 20 MB chunks (~5M tokens) were rejected with 429 forever.
    batch_chunk_requests: int = 150
    batch_chunk_mb: int = 4


def _homepage_links(data: dict, pre_impressum: Optional[str], pre_contact: Optional[str],
                    both_found: bool, *, own: Sequence[str]) -> dict:
    """The Impressum and contact form URLs of a homepage answer.

    Args:
        data: The AI's answer.
        pre_impressum: The Impressum URL the heuristic found, if any.
        pre_contact: The contact form URL the heuristic found, if any.
        both_found: The heuristic found both: the prompt had no links, so
            the AI's URLs mean nothing and the heuristic's are taken.
        own: The firm's website and its homepage after redirects. A page
            can steer the answer to a stranger's Impressum or form, so the
            AI's URLs count only on this site (:func:`same_site`).

    Returns:
        ``impressum_url`` and ``contact_form_url``: the AI's when it gave an
        absolute URL, else the heuristic's, else None.
    """
    found = {"impressum_url": pre_impressum, "contact_form_url": pre_contact}
    if both_found:
        return found
    result: dict = {}
    for key, pre_val in found.items():
        gemini_val = data.get(key)
        if not (isinstance(gemini_val, str) and gemini_val.startswith("http")):
            result[key] = pre_val or None
        elif not same_site(gemini_val, *own):
            logger.warning(f"{key} {gemini_val} is not on the firm's own site, not fetched")
            result[key] = pre_val or None
        else:
            result[key] = gemini_val
    return result


def _homepage_industry(data: dict) -> dict:
    """The industry of a homepage answer, normalised.

    The safety net behind the enum constraint: canonical labels pass
    through, known strays map to canon, anything else (incl. "Unbekannt")
    becomes "" and is re-checked after the cooldown.

    Args:
        data: The AI's answer.

    Returns:
        ``industry_category`` and ``industry_subcategory`` ("" without a category).
    """
    from shared.industry_taxonomy import normalize_category

    category = normalize_category(data.get("industry_category"))
    subcategory = (data.get("industry_subcategory") or "").strip() if category else ""
    return {"industry_category": category, "industry_subcategory": subcategory}


@dataclass
class _CompanyOutcome:
    """Result of the network/Gemini analysis phase for one company.

    Produced by ``_analyze_company`` in a pool thread, consumed by
    ``_apply_outcome`` on the worker QThread (which owns the DB connection).

    Attributes:
        website: Original website value from the DB row.
        name: Company name (for logging).
        status: "ok" | "fetch_failed" | "dedup" | "stopped" | "error".
        result_data: Column→value dict for update_company_unified_enrichment.
        form_data: Payload for upsert_contact_form_for_website, or None.
        final_url: Post-redirect URL of the homepage.
        cross_domain: True when the homepage redirected to another domain.
        log_lines: Per-company log lines, emitted as one block.
        industry_found / ceo_found / email_found / form_found: Stat flags.
        error_message: Set when status == "error".
        company_id: Row id, needed for the id-scoped company-name correction.
        company_plz: Stored postcode, compared against the impressum's.
        impressum_url_used: URL the impressum was actually read from.
        name_decision: Verdict on correcting ``companies.name``. Deliberately
            NOT part of ``result_data``: that dict is written with
            ``WHERE website = %s`` and replayed by the redirect cache, so a
            name placed there would be broadcast across every company sharing
            the site.
    """

    website: str = ""
    name: str = ""
    company_id: int = 0
    company_plz: str = ""
    impressum_url_used: str = ""
    name_decision: Optional["NameDecision"] = None
    status: str = "ok"
    result_data: dict = field(default_factory=dict)
    form_data: Optional[dict] = None
    final_url: str = ""
    cross_domain: bool = False
    log_lines: list = field(default_factory=list)
    industry_found: bool = False
    ceo_found: bool = False
    email_found: bool = False
    form_found: bool = False
    error_message: str = ""


# ---------------------------------------------------------------------------
# Worker
# ---------------------------------------------------------------------------

class UnifiedEnrichmentWorker(QThread):
    """QThread that runs the unified enrichment pipeline for a batch of companies.

    Signals:
        progress(current, total): Emitted after each company is processed.
        log_line(str): Single log message for display in the UI.
        stats_updated(dict): Intermediate stats snapshot (every 50 companies).
        finished_stats(dict): Final stats dict emitted when the run completes.
            Deliberately NOT named ``finished`` — that would shadow the
            built-in ``QThread.finished``, which the UI needs to know when
            the thread has actually stopped and the object may be released.
    """

    progress = pyqtSignal(int, int)
    log_line = pyqtSignal(str)
    stats_updated = pyqtSignal(dict)
    finished_stats = pyqtSignal(dict)

    def __init__(self, config: UnifiedEnrichmentConfig, db_manager) -> None:
        """Initialise the worker.

        Args:
            config: Run configuration.
            db_manager: The connected ``Database`` (PostgreSQL).
        """
        super().__init__()
        self._config = config
        self._db = db_manager
        self._running = True

        self._prompts: dict[str, str] = {}
        # The LLM client's waits end on Stop.
        self._gate = Gate(lambda: not self._running)
        # Set by the first analysis that found no AI entry able to answer.
        self._no_ai: Optional[LLMError] = None

    def stop(self) -> None:
        """Request a graceful stop after the current company finishes."""
        self._running = False

    def _sleep(self, seconds: float) -> None:
        """Interruptible sleep — wakes every 200 ms to check _running."""
        deadline = time.monotonic() + seconds
        while self._running and time.monotonic() < deadline:
            time.sleep(min(0.2, deadline - time.monotonic()))

    def _apply_name_correction(self, db, out: "_CompanyOutcome", stats: dict) -> None:
        """Correct ``companies.name`` for this one company, when allowed.

        The decision was already taken in :meth:`_collect_impressum_fields`;
        the database re-checks the scope gate (OSM row, sole owner of its
        website) inside the UPDATE, so a caller mistake cannot widen it.

        Never raises into the run: a rename is a nice-to-have, and losing an
        enrichment result over it would be a bad trade.

        Args:
            db: Thread-private DB manager.
            out: Outcome carrying the decision.
            stats: Run counters, updated in place.
        """
        decision = out.name_decision
        if decision is None or not decision.accept or not out.company_id:
            if decision is not None and not decision.accept:
                stats["name_skipped"] = stats.get("name_skipped", 0) + 1
            return

        try:
            outcome, previous = db.companies.update_company_name_from_impressum(
                out.company_id, decision.name, website_variants(out.website)
            )
        except Exception as exc:
            self._log(f"  ⚠ name correction failed: {exc}")
            return

        if outcome == "updated":
            stats["name_fixed"] = stats.get("name_fixed", 0) + 1
            self._log(f"  → name: '{previous}' → '{decision.name}' ({decision.reason})")
            self._journal_rename(out, previous, decision)
        else:
            stats["name_skipped"] = stats.get("name_skipped", 0) + 1

    def _journal_rename(
        self, out: "_CompanyOutcome", previous: str, decision: "NameDecision"
    ) -> None:
        """Append one rename to ``logs/company_renames.jsonl``.

        `companies.name` has no history column, so the journal is what makes a
        bad rename findable and revertible. Mirrors the append-only journal the
        send path uses for unrecorded deliveries.

        Args:
            out: Outcome of the company that was renamed.
            previous: Name before the change.
            decision: The accepted decision (name + reason).
        """
        import json as _json
        from datetime import datetime

        from shared.paths import get_app_data_dir

        record = {
            "ts": datetime.now().isoformat(timespec="seconds"),
            "company_id": out.company_id,
            "website": out.website,
            "impressum_url": out.impressum_url_used,
            "old_name": previous,
            "new_name": decision.name,
            "reason": decision.reason,
        }
        try:
            path = get_app_data_dir() / "logs" / "company_renames.jsonl"
            path.parent.mkdir(parents=True, exist_ok=True)
            with open(path, "a", encoding="utf-8") as handle:
                handle.write(_json.dumps(record, ensure_ascii=False) + "\n")
        except OSError as exc:
            self._log(f"  ⚠ could not journal the rename: {exc}")

    # =========================================================================
    # MAIN PIPELINE
    # =========================================================================

    def run(self) -> None:
        """Execute the unified enrichment pipeline."""
        llm = self._config.llm
        if llm is None or not llm.entries.entries:
            self._log(tr(K.common.ai_no_entries))
            self.finished_stats.emit({"error": tr(K.common.ai_no_entries)})
            return
        # A key or model fixed since the last run is tried again.
        llm.entries.reprobe()

        if not self._load_prompts():
            return

        # Open a dedicated DB connection for this thread.
        # A psycopg2 connection is not thread-safe when shared; using the same
        # connection from two threads causes deadlocks/corruption.
        own_db = None
        db = self._db
        try:
            if hasattr(self._db, 'config') and self._db.config:
                from database.connection import Database
                own_db = Database(self._db.config)
                # quiet=True: secondary connection must not run DDL —
                # its ACCESS EXCLUSIVE lock is blocked by the main idle-in-
                # transaction connection, hanging the worker on connect.
                own_db.connect(quiet=True)
                db = own_db
            self._log("[DEBUG] Opened dedicated DB connection for worker thread")
        except Exception as exc:
            self._log(f"[WARN] Could not open dedicated DB connection: {exc}, using shared")

        try:
            self._run_pipeline(db)
        finally:
            if own_db is not None:
                own_db.disconnect()

    def _run_pipeline(self, db) -> None:
        """Inner pipeline — uses the given DB connection (thread-local).

        Guaranteed to emit ``finished`` even if an unhandled exception escapes
        the per-company loop (e.g. DB connection drop, OOM).
        """
        stats: dict = {"processed": 0, "errors": 0, "total": 0}
        try:
            self._run_pipeline_inner(db, stats)
        except Exception as exc:
            logger.exception(f"Pipeline aborted by unhandled exception: {exc}")
            self._log(f"[FATAL] Pipeline crashed: {exc}")
            stats["errors"] += 1
        finally:
            if self._no_ai is not None:
                self._ended_by_the_ai(self._no_ai, stats)
            self.finished_stats.emit(stats)

    def _ended_by_the_ai(self, exc: LLMError, stats: dict) -> None:
        """Say why the run ended without an AI answer; mark the stats.

        Args:
            exc: ``AllEntriesOut``, ``STALLED``, or ``STOPPED`` (Stop in a wait).
            stats: The run's stats; ``error`` is set unless the user stopped.
        """
        text = enrichment_stop_text(exc)
        logger.warning(f"Unified enrichment ended, no AI answer: {exc.db_message}")
        self._log(text)
        if exc.kind is not ErrorKind.STOPPED:
            stats["error"] = text

    def _stopped_log(self, text: str) -> None:
        """Log a Stop of the user; a stop of the AI says so itself at the end."""
        if self._no_ai is None:
            self._log(text)

    def _run_pipeline_inner(self, db, stats: dict) -> None:
        """Actual pipeline body — separated so _run_pipeline can catch fatal errors."""
        self._log(f"[DEBUG] filter_sources={self._config.filter_sources}")
        self._log(f"[DEBUG] filter_industries={self._config.filter_industries}")
        self._log(f"[DEBUG] filter_countries={self._config.filter_countries}")
        self._log("[DEBUG] Querying DB...")
        query_kwargs = {
            "limit": self._config.limit,
            "filter_countries": self._config.filter_countries or None,
            "filter_industry_tags": self._config.filter_industries or None,
            "filter_source_tags": self._config.filter_sources or None,
            "filter_plz_list": self._config.filter_plz_list or None,
            "overwrite": self._config.overwrite,
            "recheck_days": self._config.recheck_days,
        }
        # filter_ids (discovery module) is passed only when set, so stand-ins
        # with the plain filter signature keep working.
        if self._config.filter_ids:
            query_kwargs["filter_ids"] = list(self._config.filter_ids)
        companies = db.enrichment.get_companies_for_unified_enrichment(**query_kwargs)
        total = len(companies)
        self._log(f"[DEBUG] DB returned {total} companies")
        if not self._running:
            self._log("Stopped by user.")
            stats["total"] = total
            return
        stats.update({
            "processed": 0,
            "hp_fetch_failed": 0,
            "industry_found": 0,
            "ceo_found": 0,
            "email_found": 0,
            "form_found": 0,
            "errors": 0,
            "propagated": 0,
            "redirect_deduped": 0,
            "total": total,
        })
        self._log(f"Loaded {total} unique websites for unified enrichment")

        redirect_cache = _RedirectCache()
        workers_n = max(1, int(self._config.parallel_workers or 1))

        if workers_n == 1:
            self._run_sequential(db, companies, redirect_cache, stats)
        else:
            self._log(f"[DEBUG] Parallel mode: {workers_n} workers")
            self._run_parallel(db, companies, redirect_cache, stats, workers_n)

        dry_tag = "  [DRY RUN]" if self._config.dry_run else ""
        self._log(
            f"Done{dry_tag}. processed={stats['processed']} "
            f"industry={stats['industry_found']} ceo={stats['ceo_found']} "
            f"email={stats['email_found']} form={stats['form_found']} "
            f"errors={stats['errors']} propagated={stats['propagated']} "
            f"redirect_deduped={stats['redirect_deduped']}"
        )

    def _run_sequential(
        self,
        db,
        companies: list,
        redirect_cache: "_RedirectCache",
        stats: dict,
    ) -> None:
        """Process companies one at a time (parallel_workers == 1)."""
        total = stats["total"]
        for idx, company in enumerate(companies, 1):
            if not self._running:
                self._stopped_log("Stopped by user.")
                break

            outcome = self._safe_analyze(company, redirect_cache)
            self._apply_outcome(db, outcome, stats, idx, total)

            self.progress.emit(idx, total)
            if idx % 50 == 0:
                self.stats_updated.emit(dict(stats))

            if self._config.forms_delay > 0 and idx < total:
                self._sleep(self._config.forms_delay)

    def _run_parallel(
        self,
        db,
        companies: list,
        redirect_cache: "_RedirectCache",
        stats: dict,
        workers_n: int,
    ) -> None:
        """Analyse companies concurrently; apply DB writes on this thread.

        Pool threads only do HTTP fetches and Gemini calls — every DB write
        happens here, on the worker QThread that owns the connection.
        Futures are submitted through a bounded window so outcome objects
        are released as soon as they are applied (constant memory at any
        company count).
        """
        from concurrent.futures import ThreadPoolExecutor

        total = stats["total"]
        done = 0
        with ThreadPoolExecutor(
            max_workers=workers_n, thread_name_prefix="unified-enrich"
        ) as pool:
            try:
                for fut in iter_completed_windowed(
                    pool,
                    companies,
                    lambda c: pool.submit(self._safe_analyze, c, redirect_cache),
                    window=workers_n * 4,
                ):
                    outcome = fut.result()
                    done += 1
                    self._apply_outcome(db, outcome, stats, done, total)
                    self.progress.emit(done, total)
                    if done % 50 == 0:
                        self.stats_updated.emit(dict(stats))
                    if not self._running:
                        self._stopped_log("Stopped by user — cancelling queued companies.")
                        break
            finally:
                pool.shutdown(wait=False, cancel_futures=True)

    def _safe_analyze(
        self, company: dict, redirect_cache: "_RedirectCache"
    ) -> "_CompanyOutcome":
        """Run ``_analyze_company`` and convert any exception into an outcome.

        When no AI entry can answer (or Stop came during an AI wait) the run
        stops: the company is returned as "stopped", so it is neither written
        nor stamped, and the other threads end their waits at once.
        """
        try:
            return self._analyze_company(company, redirect_cache)
        except Exception as exc:
            if no_answer_now(exc):
                if self._no_ai is None:
                    self._no_ai = exc
                self._running = False
                return _CompanyOutcome(website=company.get("website", ""),
                                       name=company.get("name", ""), status="stopped")
            logger.exception(
                f"Unhandled error processing {company.get('website', '')}: {exc}"
            )
            return _CompanyOutcome(
                website=company.get("website", ""),
                name=company.get("name", ""),
                status="error",
                error_message=str(exc),
            )

    def _analyze_company(
        self, company: dict, redirect_cache: "_RedirectCache"
    ) -> "_CompanyOutcome":
        """Network/Gemini phase for one company — NO database access.

        Safe to run from a pool thread. Returns a :class:`_CompanyOutcome`
        that ``_apply_outcome`` later persists on the worker thread.
        """
        from shared.http_fetcher import fetch_with_redirect_info

        out = _CompanyOutcome(
            website=company.get("website", ""),
            name=company.get("name", ""),
            company_id=int(company.get("id") or 0),
            company_plz=str(company.get("plz") or ""),
        )
        if not self._running:
            out.status = "stopped"
            return out

        # ------------------------------------------------------------------
        # STEP 1: Fetch homepage (1 HTTP) — capture final URL after redirects
        # ------------------------------------------------------------------
        fetch_result = fetch_with_redirect_info(out.website, timeout=15)
        if not fetch_result:
            out.status = "fetch_failed"
            out.log_lines.append("  → homepage fetch failed")
            return out

        raw_html = fetch_result.html
        out.final_url = fetch_result.final_url
        out.cross_domain = redirect_cache.is_cross_domain_redirect(
            out.website, out.final_url
        )

        # Check redirect cache before spending any API calls. lookup_or_claim
        # is atomic: concurrent companies resolving to the same domain wait
        # for the first one's result instead of duplicating the Gemini calls.
        cached_result, owns_claim = redirect_cache.lookup_or_claim(
            out.final_url, should_abort=lambda: not self._running
        )
        if cached_result is not None:
            tag = (
                f"redirect duplicate of {redirect_cache.final_domain(out.final_url)}"
                if out.cross_domain
                else f"domain already processed ({redirect_cache.final_domain(out.final_url)})"
            )
            out.status = "dedup"
            out.result_data = dict(cached_result)
            out.log_lines.append(f"  → skipped: {tag}")
            return out
        if not owns_claim:  # aborted while waiting for another thread
            out.status = "stopped"
            return out

        try:
            return self._analyze_claimed(redirect_cache, out, raw_html)
        except BaseException:
            # Wake waiters so they analyse the domain themselves instead of
            # hanging on a claim that will never produce a result.
            redirect_cache.release(out.final_url)
            raise

    def _analyze_claimed(
        self,
        redirect_cache: "_RedirectCache",
        out: "_CompanyOutcome",
        raw_html: str,
    ) -> "_CompanyOutcome":
        """Analysis body for a claimed domain — must store() or the caller releases.

        Args:
            redirect_cache: Per-run cache; this thread holds the claim for
                *out.final_url*'s domain.
            out: Outcome being filled in.
            raw_html: Homepage HTML already fetched by the caller.
        """
        from shared.http_fetcher import fetch_raw_html

        # ------------------------------------------------------------------
        # STEP 2: Homepage analysis — links + industry (1 Gemini call).
        # Use final_url as base_url so relative hrefs resolve against the
        # actual domain served (which may differ from website after a redirect).
        # ------------------------------------------------------------------
        hp = self._call_homepage_analyzer(raw_html, out.final_url, out.name, out.website)
        impressum_url = hp.get("impressum_url")
        contact_form_url = hp.get("contact_form_url")

        if impressum_url:
            out.result_data["impressum_url"] = impressum_url
            # Kept on the outcome too: the name gate rejects an impressum that
            # lives on another domain (a local site linking to its franchisor's).
            out.impressum_url_used = impressum_url
            out.log_lines.append(f"  → impressum: {impressum_url}")
        if contact_form_url:
            out.log_lines.append(f"  → contact form page: {contact_form_url}")
        if hp.get("industry_category"):
            out.result_data["industry_ai_category"] = hp["industry_category"]
            out.result_data["industry_ai_subcategory"] = hp.get("industry_subcategory") or ""
            out.industry_found = True
            out.log_lines.append(
                f"  → industry: {hp['industry_category']} / {hp.get('industry_subcategory', '')}"
            )

        # ------------------------------------------------------------------
        # STEP 3: Fetch impressum + contact form pages (up to 2 HTTP), then
        # analyse BOTH in a single combined Gemini call when both exist;
        # fall back to the single-page prompts when only one page fetched.
        # ------------------------------------------------------------------
        impressum_text = (
            self._fetch_impressum_text(impressum_url) if impressum_url else None
        )
        form_html = (
            fetch_raw_html(contact_form_url, timeout=15) if contact_form_url else None
        )

        # A form page was fetched only when there is a URL; without one the
        # form stays empty and form_to_payload answers None.
        form_url: str = contact_form_url or ""
        imp: dict = {}
        form: dict = {}
        if impressum_text and form_html:
            imp, form = self._call_impressum_and_form(
                impressum_text, form_html, form_url, out.name
            )
        elif impressum_text:
            imp = self._call_impressum_analyzer(impressum_text, out.name)
        elif form_html:
            form = self._call_contact_form_analyze(form_html, form_url, out.name)

        if imp:
            self._collect_impressum_fields(imp, out)

        payload = form_to_payload(form, form_url)
        if payload is not None:
            out.form_found = True
            out.form_data = payload
            out.log_lines.append(f"  → form: {payload['status']}")

        # Cache result under the final (post-redirect) domain so any later
        # company whose site redirects here skips all API calls. A failed
        # homepage analysis is released instead of stored — duplicates should
        # retry the full analysis rather than inherit a partial result.
        if hp.get("gemini_failed"):
            redirect_cache.release(out.final_url)
        else:
            redirect_cache.store(out.final_url, out.result_data.copy())

        return out

    def _collect_impressum_fields(self, imp: dict, out: "_CompanyOutcome") -> None:
        """Validate impressum output via the shared mapper and copy into *out*.

        Field/validation rules live in :func:`enrichment.result_mapping.
        impressum_to_result` (single source of truth, shared with the batch
        worker). This method only applies the result to the outcome object and
        builds the per-company log lines.
        """
        result, flags = impressum_to_result(imp, self._config.confidence_threshold)
        out.result_data.update(result)
        out.ceo_found = flags["ceo_found"]
        out.email_found = flags["email_found"]

        # The company name is judged here but kept OFF result_data on purpose:
        # that dict goes to `UPDATE … WHERE website = %s` and is replayed by the
        # redirect cache, so a name in it would spread across every company on
        # the site.
        raw_name, is_branch = parse_name_candidate(imp)
        if raw_name:
            out.name_decision = self._decide_name(
                raw_name, out, str(result.get("plz") or ""), is_branch
            )

        if flags["ceo_found"]:
            out.log_lines.append(
                f"  → CEO: {result['ceo_name']} ({result.get('ceo_gender') or '?'})"
            )
        if flags["email_found"]:
            out.log_lines.append(f"  → email: {result['email']}")
        if any(k in result for k in ("address", "plz", "city")):
            out.log_lines.append(
                f"  → address: {result.get('address')}, "
                f"{result.get('plz')} {result.get('city')}, {result.get('country')}"
            )

    def _decide_name(
        self,
        raw_name: str,
        out: "_CompanyOutcome",
        impressum_plz: str,
        is_branch: bool,
    ) -> "NameDecision":
        """Judge one impressum name candidate against the safety gates.

        The only extension point of the name rules: subclasses that create
        companies instead of correcting them (the e-mail lead import) relax the
        gates that exist to protect a name already in the database. Every other
        veto stays where it is, in :func:`~enrichment.company_name.
        decide_company_name`.

        Args:
            raw_name: Raw ``company_name`` from the model.
            out: Outcome of the company being analysed.
            impressum_plz: Postcode read off the impressum.
            is_branch: The model flagged a parent/chain entity.

        Returns:
            The verdict; ``accept=False`` leaves ``companies.name`` alone.
        """
        return decide_company_name(
            raw_name,
            current_name=out.name,
            website=out.website,
            impressum_url=out.impressum_url_used,
            final_url=out.final_url,
            cross_domain=out.cross_domain,
            company_plz=out.company_plz,
            impressum_plz=impressum_plz,
            is_branch=is_branch,
        )

    def _apply_outcome(
        self,
        db,
        out: "_CompanyOutcome",
        stats: dict,
        idx: int,
        total: int,
    ) -> None:
        """Persist one company's outcome and update stats — worker thread only."""
        self._log(
            "\n".join([f"[{idx}/{total}] {out.name} — {out.website}", *out.log_lines])
        )

        if out.status == "stopped":
            return
        if out.status == "error":
            stats["errors"] += 1
            self._log(f"  → ERROR: {out.error_message} — skipping, continuing")
            return

        # Stamp the cooldown for every genuinely attempted website (found or
        # not, even fetch-failed) so re-runs skip it for recheck_days.
        if not self._config.dry_run:
            db.enrichment.mark_unified_checked(out.website)

        if out.status == "fetch_failed":
            stats["hp_fetch_failed"] += 1
            return

        if out.status == "dedup":
            if not self._config.dry_run:
                if out.result_data:
                    count = db.enrichment.update_company_unified_enrichment(
                        out.website,
                        out.result_data,
                        overwrite_contacts=self._config.overwrite,
                    )
                    if count > 1:
                        stats["propagated"] += count - 1
                # Record the redirect for dedup'd companies too, so future
                # runs can skip them via the final_url filter in
                # get_companies_for_unified_enrichment.
                if out.cross_domain:
                    db.enrichment.save_company_final_url(out.website, out.final_url)
            stats["redirect_deduped"] += 1
            stats["processed"] += 1
            return

        # status == "ok"
        stats["industry_found"] += int(out.industry_found)
        stats["ceo_found"] += int(out.ceo_found)
        stats["email_found"] += int(out.email_found)
        stats["form_found"] += int(out.form_found)

        if not self._config.dry_run:
            if out.form_data is not None:
                db.forms.upsert_contact_form_for_website(out.website, out.form_data)

            if out.result_data:
                count = db.enrichment.update_company_unified_enrichment(
                    out.website,
                    out.result_data,
                    overwrite_contacts=self._config.overwrite,
                )
                if count > 1:
                    stats["propagated"] += count - 1
                    self._log(f"  → propagated to {count - 1} sibling(s)")

            self._apply_name_correction(db, out, stats)

            # Persist final_url when site crossed a domain boundary on redirect,
            # so future runs skip companies whose website is already a known
            # redirect target (via get_companies_for_unified_enrichment).
            if out.cross_domain:
                db.enrichment.save_company_final_url(out.website, out.final_url)
                self._log(
                    f"  → redirect recorded: {out.website} → "
                    f"{_RedirectCache._domain(out.final_url)}"
                )

        stats["processed"] += 1

    # =========================================================================
    # GEMINI CALLS
    # =========================================================================

    def _ask(self, prompt: str, values: dict[str, str], pii: Policy, firm: str,
             schema: Optional[dict] = None) -> str:
        """One AI call through the LLM client, as a JSON answer, placeholders restored.

        The page text goes in *values*, never spliced into *prompt*: only
        the values go through the privacy filter. The answer gets the
        originals back, so a URL or a form field's value is the page's own.

        Args:
            prompt: The prompt, with a ``{name}`` slot for each of *values*;
                URLs are spliced in (they are not filtered).
            values: The page text for its slots.
            pii: What the privacy filter removes (the homepage and form pages
                ``FULL_HTML``, the Impressum analyzers ``MINIMISE``).
            firm: The firm's own name as the database holds it: never
                removed as a person by the privacy filter.
            schema: Optional answer schema (constrained decoding — e.g. the
                industry enum for the homepage analyzer).

        Returns:
            The answer text.

        Raises:
            LLMError: See :mod:`shared.llm.retry`; "no AI entry can answer
                now" and Stop propagate through every analyzer.
        """
        # JSON response mode: no markdown fences, no prose.
        result = self._llm.generate_prompt(
            prompt, values, task="enrichment", pii=pii, keep=[firm], schema=schema, as_json=True,
            gate=self._gate, on_event=self._on_llm_event)
        return restore_exact(result.text, result.placeholders)

    @property
    def _llm(self) -> LLMClient:
        """The LLM client; :meth:`run` does not start without one.

        Raises:
            RuntimeError: The run has no LLM client.
        """
        llm = self._config.llm
        if llm is None:
            raise RuntimeError("UnifiedEnrichmentWorker has no LLM client")
        return llm

    def _on_llm_event(self, event: LLMEvent) -> None:
        """Show the LLM client's failovers and waits in the log."""
        text = event_text(event)
        if text:
            self._log(text)

    def _call_homepage_analyzer(self, html: str, base_url: str, firm: str = "",
                                website: str = "") -> dict:
        """Analyse homepage: find impressum URL, contact form URL, and industry.

        A heuristic (regex + JS links) looks for both URLs first. When it
        finds both, the AI gets a lean prompt (title, meta, headings, body
        text; no links) for the industry only; else the full prompt with links.

        Args:
            html: Homepage HTML (full raw; distilled internally before the prompt).
            base_url: Homepage URL after redirects (for absolute URL resolution).
            firm: The firm's own name as the database holds it: never
                removed as a person by the privacy filter.
            website: The firm's stored website; with *base_url* its own site.

        Returns:
            Dict with keys: impressum_url, contact_form_url,
            industry_category, industry_subcategory. All may be None/empty.
        """
        template = self._prompts.get("homepage_analyzer", "")
        if not template:
            return {}

        # --- Heuristic pre-filter (free, no Gemini call) ---
        pre_impressum, pre_contact = find_links_heuristic(html, base_url)
        both_found = bool(pre_impressum and pre_contact)
        essentials = extract_homepage_essentials(html, include_links=not both_found)
        prompt = template.replace("{base_url}", base_url)
        from shared.industry_taxonomy import homepage_response_schema
        try:
            raw = self._ask(prompt, {"html": essentials}, Policy.FULL_HTML, firm,
                            homepage_response_schema())
            data = self._parse_json(raw)
            data = data if isinstance(data, dict) else {}
            return {**_homepage_links(data, pre_impressum, pre_contact, both_found,
                                      own=(base_url, website)),
                    **_homepage_industry(data)}
        except Exception as exc:
            if no_answer_now(exc):
                raise
            logger.error(f"homepage_analyzer failed for {base_url}: {exc}")
            # Return heuristic results so pipeline continues even on Gemini
            # failure; gemini_failed tells the caller not to cache this result.
            return {
                "impressum_url": pre_impressum,
                "contact_form_url": pre_contact,
                "industry_category": "",
                "industry_subcategory": "",
                "gemini_failed": True,
            }

    def _call_impressum_analyzer(self, impressum_text: str, firm: str = "") -> dict:
        """Analyse impressum text: extract CEO name, gender, confidence, and email.

        Single Gemini call combining CEO extraction and email finding.

        Args:
            impressum_text: Plain text content of the impressum page.
            firm: The firm's own name as the database holds it: never
                removed as a person by the privacy filter.

        Returns:
            Dict with keys: ceo_name, ceo_gender, found (bool), confidence (float),
            email (str | None).
        """
        template = self._prompts.get("impressum_analyzer", "")
        if not template:
            return {"found": False}
        try:
            raw = self._ask(template, {"impressum_text": impressum_text}, Policy.MINIMISE, firm)
            data = self._parse_json(raw)
            if not isinstance(data, dict):
                return {"found": False}
            return data
        except Exception as exc:
            if no_answer_now(exc):
                raise
            logger.error(f"impressum_analyzer failed: {exc}")
            return {"found": False}

    def _call_impressum_and_form(
        self, impressum_text: str, form_html: str, page_url: str, firm: str = ""
    ) -> tuple[dict, dict]:
        """Analyse impressum AND contact form in a single combined Gemini call.

        Saves one full API round-trip per company compared to calling
        ``_call_impressum_analyzer`` and ``_call_contact_form_analyze``
        separately. Falls back to two single calls when the combined prompt
        is missing or the response cannot be parsed.

        Args:
            impressum_text: Plain text of the impressum page.
            form_html: HTML of the contact form page (distilled internally).
            page_url: URL of the contact form page (injected into the prompt).
            firm: The firm's own name as the database holds it: never
                removed as a person by the privacy filter.

        Returns:
            Tuple ``(impressum_dict, form_dict)`` matching the return shapes
            of the two single-call methods.
        """
        template = self._prompts.get("impressum_contact_analyzer", "")
        combined = (self._ask_combined(template, impressum_text, form_html, page_url, firm)
                    if template else None)
        if combined is not None:
            return combined
        return (
            self._call_impressum_analyzer(impressum_text, firm),
            self._call_contact_form_analyze(form_html, page_url, firm),
        )

    def _ask_combined(
        self, template: str, impressum_text: str, form_html: str, page_url: str, firm: str
    ) -> Optional[tuple[dict, dict]]:
        """The combined Impressum and form call; None when its answer is unusable.

        Args:
            template: The combined prompt.
            impressum_text: Plain text of the impressum page.
            form_html: HTML of the contact form page (distilled here).
            page_url: URL of the contact form page (spliced in, unfiltered).
            firm: The firm's own name, never removed as a person.

        Raises:
            LLMError: "No AI entry can answer now" and Stop propagate.
        """
        values = {"impressum_text": impressum_text,
                  "form_html": extract_form_essentials(form_html)}
        try:
            raw = self._ask(template.replace("{page_url}", page_url), values, Policy.MINIMISE,
                            firm)
            data = self._parse_json(raw)
        except Exception as exc:
            if no_answer_now(exc):
                raise
            logger.error(f"impressum_contact_analyzer failed for {page_url}: {exc}")
            return None
        if isinstance(data, dict):
            imp, form = data.get("impressum"), data.get("contact_form")
            if isinstance(imp, dict) or isinstance(form, dict):
                return (imp if isinstance(imp, dict) else {"found": False},
                        form if isinstance(form, dict) else {"found": False})
        logger.warning(f"impressum_contact_analyzer returned unexpected shape for "
                       f"{page_url} — falling back to single calls")
        return None

    def _call_contact_form_analyze(self, html: str, page_url: str, firm: str = "") -> dict:
        """Analyse contact form structure from page HTML.

        Args:
            html: HTML of the contact form page (capped at 100 KB).
            page_url: URL of the page (injected into the prompt).
            firm: The firm's own name as the database holds it: never
                removed as a person by the privacy filter.

        Returns:
            Dict with keys: found, form_action, form_method, fields,
            has_captcha, is_js_only.
        """
        template = self._prompts.get("contact_analyze_form", "")
        if not template:
            return {"found": False}
        try:
            raw = self._ask(template.replace("{page_url}", page_url),
                            {"html": extract_form_essentials(html)}, Policy.FULL_HTML, firm)
            data = self._parse_json(raw)
            if not isinstance(data, dict):
                return {"found": False}
            return data
        except Exception as exc:
            if no_answer_now(exc):
                raise
            logger.error(f"contact_form_analyze failed for {page_url}: {exc}")
            return {"found": False}

    # =========================================================================
    # PRIVATE — IMPRESSUM FETCH
    # =========================================================================

    def _fetch_impressum_text(self, url: str) -> Optional[str]:
        """Fetch impressum page and return condensed plain text (max 10 000 chars).

        Args:
            url: Absolute URL of the impressum page.

        Returns:
            Plain text content (anchor-condensed), or None on failure.
        """
        from bs4 import BeautifulSoup
        from shared.http_fetcher import fetch_raw_html

        html = fetch_raw_html(url, timeout=15)
        if not html:
            return None
        try:
            soup = BeautifulSoup(html, "html.parser")
            for tag in soup(["script", "style", "nav", "footer", "header", "aside"]):
                tag.decompose()
            text = " ".join(soup.get_text(separator=" ", strip=True).split())
            return condense_impressum_text(text)
        except Exception as exc:
            logger.warning(f"Impressum text extraction failed for {url}: {exc}")
            return None

    # =========================================================================
    # PRIVATE — HELPERS
    # =========================================================================

    def _load_prompts(self) -> bool:
        """Load all required prompt files into self._prompts.

        Returns:
            True on success, False if a required prompt file is missing.
        """
        from shared.paths import get_resource_path
        from shared.industry_taxonomy import inject_categories

        required = {
            "homepage_analyzer":   "prompts/homepage_analyzer.txt",
            "impressum_analyzer":  "prompts/impressum_analyzer.txt",
            "contact_analyze_form": "prompts/contact_analyze_form.txt",
        }
        for name, path in required.items():
            try:
                resolved = get_resource_path(path)
                with open(resolved, encoding="utf-8") as fh:
                    # Category guide is generated from the taxonomy module
                    # ({industry_categories} placeholder) so prompt and enum
                    # can never drift apart. No-op for prompts without it.
                    self._prompts[name] = inject_categories(fh.read())
            except Exception as exc:
                self._log(f"[ERROR] Cannot read {path}: {exc}")
                self.finished_stats.emit({"error": str(exc)})
                return False

        # Optional combined prompt — when missing, the worker transparently
        # falls back to the two single-page prompts (one extra API call).
        optional = {
            "impressum_contact_analyzer": "prompts/impressum_contact_analyzer.txt",
        }
        for name, path in optional.items():
            try:
                resolved = get_resource_path(path)
                with open(resolved, encoding="utf-8") as fh:
                    self._prompts[name] = fh.read()
            except Exception as exc:
                logger.warning(f"Optional prompt {path} not loaded: {exc}")
        return True

    # Shared JSON parser (enrichment.result_mapping.parse_json). Kept as a
    # static method so existing callers/tests (self._parse_json /
    # UnifiedEnrichmentWorker._parse_json) keep working unchanged.
    _parse_json = staticmethod(parse_json)

    def _log(self, message: str) -> None:
        """Emit a log line to the UI and Python logger.

        Args:
            message: Human-readable log message.
        """
        logger.info(message)
        self.log_line.emit(message)
