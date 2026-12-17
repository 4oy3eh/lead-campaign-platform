#!/usr/bin/env python3
"""EmailLeadImportWorker — a list of e-mail addresses becomes real leads.

The customer supplies two things, once: a batch of addresses and the source
they came from. Everything a campaign needs after that is derived here:

    address ─► domain ─► live website ─► scrape ─► company row
                │           │              │
                │           │              └─ name, CEO, address, industry,
                │           │                 contact form (Gemini)
                │           └─ HTTP probe: parked / expired / dead → dropped
                └─ freemail, noreply@, portal, duplicate, already known → dropped

A candidate that fails any stage is **dropped, not stored**: half a lead is
worse than none, because a campaign would post a letter to "muster-gmbh.de".
Nothing is written until the company name is known, so no cleanup pass is
needed and an aborted run leaves no residue.

Why this is a subclass of :class:`~workers.unified_enrichment_worker.
UnifiedEnrichmentWorker` rather than a pipeline of its own: the scrape it needs
— homepage → impressum + contact form, one or two Gemini calls, redirect
dedup, parallel analysis — is exactly the enrichment that already runs over
every other lead in the database. Reusing it is what makes an imported address
indistinguishable from a company the app has worked with from the start, which
is the whole point of the feature. Only the two ends differ, and those are the
two methods overridden here:

* :meth:`_run_pipeline_inner` — the batch comes from the user's list instead of
  from a database query, and passes the cheap filters and the liveness probe
  (:mod:`shared.email_leads`) first.
* :meth:`_apply_outcome` — each result is INSERTed as a new company instead of
  UPDATEd onto an existing one, or dropped with a reason.

Plus :meth:`_decide_name`, which relaxes exactly one name gate: the rule that
protects a stored company name has nothing to protect here, because the row
does not exist yet.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Optional

from shared.llm.client import make_llm
from shared.org_key import registered_domain
from enrichment.company_name import NameDecision, decide_company_name
from shared.email_leads import (
    MAX_EMAILS,
    REJECT_DEAD,
    REJECT_DUPLICATE,
    REJECT_ERROR,
    REJECT_EXISTING,
    REJECT_NO_NAME,
    REJECT_OFFSITE,
    STATUS_IMPORTED,
    STATUS_PENDING,
    EmailLead,
    count_by_status,
    mark_existing,
    prefilter,
    probe_domains,
    report_lines_de,
)
from workers.unified_enrichment_worker import (
    UnifiedEnrichmentConfig,
    UnifiedEnrichmentWorker,
    _CompanyOutcome,
)

logger = logging.getLogger(__name__)

#: Name-gate verdicts that mean "the page belongs to someone else", which is a
#: different finding for the customer than "no name on the page".
_OFFSITE_REASONS = frozenset({"redirect_offsite", "impressum_offsite"})


@dataclass
class EmailLeadImportConfig(UnifiedEnrichmentConfig):
    """One e-mail import run.

    Extends the enrichment config because the scrape phase *is* a unified
    enrichment run and reads its settings (model, key pool, parallelism,
    confidence threshold) from there unchanged.

    Attributes:
        emails: Addresses as extracted from the paste box or the file.
        source: ``companies.source`` for every row this run writes. The campaign
            filter matches it literally, so it is taken from the user verbatim.
        fetch_timeout: Per-domain timeout of the liveness probe, in seconds.
        parallel_fetch: Concurrent liveness probes.
    """

    emails: list = field(default_factory=list)
    source: str = ""
    fetch_timeout: int = 15
    parallel_fetch: int = 8


class EmailLeadImportWorker(UnifiedEnrichmentWorker):
    """Turns a batch of e-mail addresses into enriched company rows.

    Signals (all inherited, so the tab wires the same set as the enrichers):
        progress(current, total): Position inside the current phase.
        log_line(str): One human-readable line for the log pane.
        stats_updated(dict): Snapshot every 50 companies.
        finished_stats(dict): Terminal result. Keys: ``imported`` (int),
            ``ids`` (list[int]), ``source`` (str), ``read`` (int),
            ``counts`` (status → count), ``report`` (German summary lines),
            ``existing`` (``{company_id: current source}`` of the companies
            the list names that the database already had), plus the
            enrichment counters and ``error`` when the run never
            started. Deliberately not named ``finished`` — that would shadow
            ``QThread.finished``.
    """

    # The base class stores the config; here it is the import's subclass.
    _config: EmailLeadImportConfig

    def __init__(self, config: EmailLeadImportConfig, db_manager) -> None:
        """Initialise the worker.

        Args:
            config: Run configuration.
            db_manager: Connected manager; the base class derives a
                thread-private connection from it.
        """
        super().__init__(config, db_manager)
        self._leads: list[EmailLead] = []
        self._by_website: dict[str, EmailLead] = {}

    # ------------------------------------------------------------------
    # Pipeline
    # ------------------------------------------------------------------

    def _run_pipeline_inner(self, db, stats: dict) -> None:
        """Run the four phases over the configured address list.

        Args:
            db: Thread-private DB manager opened by the base class.
            stats: Stats dict the base class emits with ``finished_stats``;
                filled in place so every exit path reports the same shape.
        """
        source = str(self._config.source or "").strip()
        emails = list(self._config.emails or [])[:MAX_EMAILS]
        stats.update({
            "imported": 0,
            "ids": [],
            "dry_run": bool(self._config.dry_run),
            "source": source,
            "read": len(emails),
            "counts": {},
            "report": [],
            "existing": {},
            "industry_found": 0,
            "ceo_found": 0,
            "email_found": 0,
            "form_found": 0,
            "hp_fetch_failed": 0,
            "propagated": 0,
            "redirect_deduped": 0,
        })
        if not source:
            self._log("[ERROR] Keine Quelle angegeben — nichts wurde importiert.")
            stats["error"] = "no source"
            return
        if not emails:
            self._log("Keine E-Mail-Adressen gefunden — nichts zu tun.")
            return

        self._log(f"{len(emails)} Adresse(n) gelesen. Quelle: {source}")
        alive = self._select_candidates(db, emails)
        if alive and self._running:
            self._scrape_and_store(db, alive, stats)

        stats["existing"] = self._existing_sources(db)
        stats["counts"] = count_by_status(self._leads)
        stats["report"] = report_lines_de(self._leads, self._config.dry_run)
        self._report(stats)

    def _select_candidates(self, db, emails: list) -> list[EmailLead]:
        """Phases 1–2: cheap filters, database duplicates, liveness probe.

        Args:
            db: Thread-private DB manager.
            emails: Addresses to consider, already capped at :data:`MAX_EMAILS`.

        Returns:
            Candidates whose domain answered over HTTP.
        """
        from discovery.candidate_filter import load_denylist
        from shared.http_fetcher import fetch_with_diagnostics

        self._leads = prefilter(emails, denylist=load_denylist())
        pending = [lead for lead in self._leads if lead.status == STATUS_PENDING]
        dropped = len(self._leads) - len(pending)
        self._log(
            f"Vorpruefung: {len(pending)} verwertbare Domain(s), "
            f"{dropped} Adresse(n) aussortiert."
        )
        if not pending or not self._running:
            return []

        self._mark_known(db, pending)
        pending = [lead for lead in self._leads if lead.status == STATUS_PENDING]
        if not pending or not self._running:
            return []

        self._log(f"{len(pending)} Domain(s) werden geprueft ...")
        alive = probe_domains(
            self._leads,
            fetch_with_diagnostics,
            timeout=int(self._config.fetch_timeout),
            parallel=int(self._config.parallel_fetch),
            is_stopped=lambda: not self._running,
            on_progress=lambda done, total: self.progress.emit(done, total),
        )
        dead = sum(1 for lead in self._leads if lead.status == REJECT_DEAD)
        self._log(f"{len(alive)} Webseite(n) erreichbar, {dead} nicht.")
        return alive

    def _mark_known(self, db, pending: list[EmailLead]) -> None:
        """Drop candidates whose domain or address the database already has.

        A lookup failure is not fatal: the worst case is a second row for a
        company the DB already knows, which the customer can undo — losing the
        whole import over a failed SELECT would be worse.

        Args:
            db: Thread-private DB manager.
            pending: Candidates that survived the cheap filters.
        """
        by_domain: dict = {}
        by_email: dict = {}
        try:
            by_domain = db.companies.find_companies_by_domains(
                sorted({lead.domain for lead in pending})
            )
            _, by_email = db.companies.find_existing_companies(
                [], sorted({lead.email for lead in pending})
            )
        except Exception as exc:
            logger.warning(f"Duplicate lookup failed: {exc}")
            self._log(f"[WARN] Abgleich mit der Datenbank fehlgeschlagen: {exc}")
            return

        mark_existing(self._leads, by_domain, by_email)
        known = sum(1 for lead in self._leads if lead.company_id and lead.rejected)
        if known:
            self._log(f"{known} Firma/Firmen sind bereits in der Datenbank.")

    def _existing_sources(self, db) -> dict[int, Optional[str]]:
        """Return the current source of every already-known company of the run.

        The worker only reports them; whether any of them moves to this
        import's source is the user's decision, made in the tab afterwards.
        A failed lookup costs only that offer, never the import itself.

        Args:
            db: Thread-private DB manager.

        Returns:
            ``{company_id: source}``; empty when there are none or on error.
        """
        ids = sorted({
            lead.company_id for lead in self._leads
            if lead.status == REJECT_EXISTING and lead.company_id
        })
        if not ids:
            return {}
        try:
            return db.companies.get_company_sources(ids)
        except Exception as exc:
            logger.warning(f"Source lookup of known companies failed: {exc}")
            self._log(f"[WARN] Quellen der vorhandenen Firmen nicht lesbar: {exc}")
            return {}

    def _scrape_and_store(self, db, alive: list[EmailLead], stats: dict) -> None:
        """Phase 3: run the enrichment scrape over the live domains.

        The analysis and its concurrency come from the base class unchanged;
        only the per-result write (:meth:`_apply_outcome`) differs.

        Args:
            db: Thread-private DB manager.
            alive: Candidates whose domain answered.
            stats: Run stats, updated in place.
        """
        from workers.unified_enrichment_worker import _RedirectCache

        self._by_website = {lead.website: lead for lead in alive}
        # The scrape reads a company row; these have none yet, so the fields it
        # looks at are given as empty — which is also what tells the name gate
        # that there is no stored name to protect.
        companies = [
            {"id": 0, "name": "", "website": lead.website, "plz": ""}
            for lead in alive
        ]
        stats["total"] = len(companies)
        self._log(f"\n{len(companies)} Webseite(n) werden ausgelesen (KI) ...")

        redirect_cache = _RedirectCache()
        workers_n = max(1, int(self._config.parallel_workers or 1))
        if workers_n == 1:
            self._run_sequential(db, companies, redirect_cache, stats)
        else:
            self._run_parallel(db, companies, redirect_cache, stats, workers_n)

    # ------------------------------------------------------------------
    # Per-company write
    # ------------------------------------------------------------------

    def _apply_outcome(
        self,
        db,
        out: _CompanyOutcome,
        stats: dict,
        idx: int,
        total: int,
    ) -> None:
        """Insert one analysed candidate, or drop it with a reason.

        Runs on the worker thread, which owns the DB connection — the pool
        threads that produced *out* never touch the database.

        Args:
            db: Thread-private DB manager.
            out: Analysis result for one candidate.
            stats: Run stats, updated in place.
            idx: 1-based position in the batch.
            total: Batch size.
        """
        lead = self._by_website.get(out.website)
        if lead is None:  # cannot happen; a stray outcome must not crash the run
            logger.warning(f"Outcome for an unknown website: {out.website}")
            return
        self._log(
            "\n".join([f"[{idx}/{total}] {lead.email} — {out.website}", *out.log_lines])
        )

        if out.status == "stopped":
            return
        if out.status == "error":
            lead.reject(REJECT_ERROR, out.error_message)
            stats["errors"] += 1
            self._log(f"  → verworfen: {lead.reason_de()}")
            return
        if out.status == "fetch_failed":
            # Answered the probe minutes ago, not now — still a dead site.
            lead.reject(REJECT_DEAD, "Seite nicht mehr erreichbar")
            stats["hp_fetch_failed"] += 1
            self._log(f"  → verworfen: {lead.reason_de()}")
            return
        if out.status == "dedup":
            lead.reject(
                REJECT_DUPLICATE,
                f"gleiche Webseite wie eine andere Adresse "
                f"({_redirect_domain(out.final_url)})",
            )
            stats["redirect_deduped"] += 1
            self._log(f"  → verworfen: {lead.reason_de()}")
            return

        decision = out.name_decision
        if decision is None or not decision.accept:
            reason = decision.reason if decision is not None else "kein Impressum"
            status = REJECT_OFFSITE if reason in _OFFSITE_REASONS else REJECT_NO_NAME
            lead.reject(status, reason)
            self._log(f"  → verworfen: {lead.reason_de()}")
            return

        lead.name = decision.name
        found_email = str((out.result_data or {}).get("email") or "")
        if found_email and found_email != lead.email:
            self._log(f"  → Impressum nennt zusaetzlich: {found_email}")
        stats["industry_found"] += int(out.industry_found)
        stats["ceo_found"] += int(out.ceo_found)
        stats["email_found"] += int(out.email_found)
        stats["form_found"] += int(out.form_found)
        stats["processed"] += 1

        if self._config.dry_run:
            # Counted, because "would have become a lead" is the answer a test
            # run is asked for. ``ids`` stays empty, so nothing is undoable and
            # the tab knows not to claim the database changed.
            lead.status = STATUS_IMPORTED
            stats["imported"] += 1
            self._log(f"  → [Testlauf] waere importiert: {lead.name}")
            return

        self._insert(db, lead, out, stats)

    def _insert(
        self, db, lead: EmailLead, out: _CompanyOutcome, stats: dict
    ) -> None:
        """Write one lead and the bookkeeping that belongs with it.

        Args:
            db: Thread-private DB manager.
            lead: Candidate to store; updated in place.
            out: Its analysis result.
            stats: Run stats, updated in place.
        """
        try:
            company_id = db.companies.insert_email_lead(self._row_for(lead, out))
        except Exception as exc:
            logger.error(f"Insert failed for {lead.email}: {exc}", exc_info=True)
            company_id = 0
        if not company_id:
            lead.reject(REJECT_ERROR, "konnte nicht gespeichert werden")
            stats["errors"] += 1
            self._log(f"  → verworfen: {lead.reason_de()}")
            return

        lead.company_id = company_id
        lead.status = STATUS_IMPORTED
        stats["imported"] += 1
        stats["ids"].append(company_id)
        self._log(f"  → importiert als Firma Nr. {company_id}: {lead.name}")

        # Bookkeeping the enrichment run would have written for this row. Each
        # is a nice-to-have: none of them may cost us the lead we just stored.
        if out.form_data is not None:
            self._try(
                lambda: db.forms.upsert_contact_form_for_website(out.website, out.form_data),
                "Kontaktformular",
            )
        if out.cross_domain and out.final_url:
            self._try(
                lambda: db.enrichment.save_company_final_url(out.website, out.final_url),
                "Redirect-Ziel",
            )

    def _row_for(self, lead: EmailLead, out: _CompanyOutcome) -> dict:
        """Build the ``companies`` row for one imported lead.

        The user's address wins over the one found in the impressum: it is what
        the customer bought and wants written to, and an impressum address is
        often a second mailbox at the same company rather than a correction
        (measured: ``info@hersteller.example`` in, ``kundenservice@hersteller.example`` on the
        page). The difference is logged by the caller, never silently applied.

        Args:
            lead: The candidate, with its name already decided.
            out: Its analysis result.

        Returns:
            Column → value dict for ``insert_email_lead``.
        """
        row = {
            key: value for key, value in (out.result_data or {}).items()
            if key != "email"
        }
        row.update({
            "name": lead.name,
            "website": lead.website,
            "email": lead.email,
            "source": self._config.source.strip(),
        })
        if out.cross_domain and out.final_url:
            row["final_url"] = out.final_url
        return row

    def _try(self, action, what: str) -> None:
        """Run *action*, turning a failure into a log line.

        Args:
            action: Zero-argument callable doing one optional DB write.
            what: German noun for the log line.
        """
        try:
            action()
        except Exception as exc:
            logger.warning(f"Optional write ({what}) failed: {exc}")
            self._log(f"  ⚠ {what} konnte nicht gespeichert werden: {exc}")

    # ------------------------------------------------------------------
    # Name rules
    # ------------------------------------------------------------------

    def _decide_name(
        self,
        raw_name: str,
        out: _CompanyOutcome,
        impressum_plz: str,
        is_branch: bool,
    ) -> NameDecision:
        """Judge the impressum name for a company that does not exist yet.

        Two gates are adjusted, both for the same reason — there is no stored
        row to protect:

        * the legal-form upgrade rule is off, so "Malerbetrieb Klaus Bauer" is
          accepted. Rejecting it would throw away the lead entirely, since a
          lead without a name is not imported at all;
        * attribution is decided on registrable domains instead of hosts, so a
          redirect or an impressum inside the same domain
          (``muster.de`` → ``shop.muster.de``) is not off-site. Comparing hosts
          is right when the row may belong to a company that does not own the
          site — a franchise page linking to its franchisor; here the address
          itself proves who owns the domain.

        Every other veto — bot walls, an impressum on a genuinely foreign
        domain, the model's own branch flag — applies unchanged.

        Args:
            raw_name: Raw ``company_name`` from the model.
            out: Outcome of the candidate being analysed.
            impressum_plz: Postcode read off the impressum.
            is_branch: The model flagged a parent/chain entity.

        Returns:
            The verdict; a rejection drops the candidate.
        """
        site = registered_domain(out.website)
        reached = registered_domain(out.final_url) or site
        impressum = registered_domain(out.impressum_url_used)
        return decide_company_name(
            raw_name,
            current_name="",
            website=out.website,
            impressum_url=out.impressum_url_used,
            final_url=out.final_url,
            cross_domain=bool(out.cross_domain) and site != reached,
            # An empty impressum domain contradicts nothing — same as the
            # default host comparison, which treats a missing URL as agreeing.
            impressum_offsite=bool(impressum) and impressum != reached,
            company_plz="",
            impressum_plz=impressum_plz,
            is_branch=is_branch,
            require_legal_form=False,
        )

    # ------------------------------------------------------------------
    # Reporting
    # ------------------------------------------------------------------

    def _report(self, stats: dict) -> None:
        """Emit the closing summary.

        Args:
            stats: Finished run stats.
        """
        tag = "  [Testlauf — nichts gespeichert]" if self._config.dry_run else ""
        self._log(f"\nFertig{tag}.")
        for line in stats["report"]:
            self._log(f"  {line}")
        if not stats["imported"]:
            self._log(
                "  Keine Firma importiert — die Liste enthielt keine "
                "verwertbare Firmen-Domain."
            )
        elif self._config.dry_run:
            self._log(
                "  Testlauf: nichts gespeichert. Ohne den Haken wuerden diese "
                "Firmen angelegt."
            )


def _redirect_domain(url: str) -> str:
    """Return the bare domain of *url* for a log line.

    Args:
        url: Any URL.
    """
    from enrichment.redirect_cache import RedirectCache

    return RedirectCache._domain(url or "")


def build_config(
    emails: list,
    source: str,
    app_config,
    dry_run: bool = False,
) -> EmailLeadImportConfig:
    """Assemble a run configuration from the application config.

    Kept next to the worker so the tab does not have to know which enrichment
    settings the scrape phase reads.

    Args:
        emails: Addresses to import.
        source: ``companies.source`` for the batch.
        app_config: ConfigManager instance; the scrape asks the process-wide
            LLM client (``make_llm``) built from its settings.
        dry_run: Analyse and report, but write nothing.

    Returns:
        A ready :class:`EmailLeadImportConfig`.
    """
    settings = app_config.settings
    return EmailLeadImportConfig(
        emails=list(emails),
        source=source,
        dry_run=dry_run,
        llm=make_llm(settings),
        parallel_workers=settings.gemini.parallel_workers,
        # A settings section of its own:
        # reading discovery's would couple two features that only happen to
        # probe domains the same way.
        fetch_timeout=settings.email_import.fetch_timeout,
        parallel_fetch=settings.email_import.parallel_fetch,
        # A freshly imported address has never been enriched, and the scrape
        # here IS its first enrichment pass — no cooldown can apply to it.
        recheck_days=0,
    )
