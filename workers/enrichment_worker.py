"""QThread worker for all database enrichment and validation tasks.

Modes:
    VALIDATORS      — run company validator pipeline (website, junk, country, Germany)
    CEO_VALIDATE    — validate existing CEO names via the AI (batch 20)
    CEO_EXTRACT     — extract CEO names from impressum pages via the AI (1 per request)
    CEO_FIX_DIRTY   — fix CEO names containing newlines / extra text
    CEO_FIX_QUALITY — fix CEO quality issues (missing gender, short first word, bad capitalisation)
    CONTACT_FORMS   — analyse company websites for contact forms
    OSM_ID_BACKFILL — query Overpass to fill osm_id for existing companies that lack it
    WEBSITE_FINDER  — find missing websites from the model's knowledge, or with a
                      Google search when the run asks for it (Gemini entries only)

Every AI call goes through the process-wide LLM client (``EnrichmentConfig.llm``)
with the run's Stop. When no AI entry can answer (all out, or ten minutes of
limits or outages) the run ends with a German text; the firms not reached
keep their data for the next start.
"""
from __future__ import annotations

import json
import logging
import re
import tempfile
import time
from collections.abc import Callable
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path

from PyQt6.QtCore import QThread, pyqtSignal

from discovery.candidate_filter import is_denylisted, normalize_domain
from shared.llm.errors import ErrorKind, LLMError, no_answer_now
from shared.llm.gate import Gate
from shared.llm.pii import Policy
from shared.llm.retry import LLMEvent
from shared.i18n import tr
from shared.i18n_keys import K
from workers.llm_status import enrichment_stop_text, event_text, search_reset_time
from workers.worker_base import OwnConnectionError, WorkerBase

if TYPE_CHECKING:
    from database.connection import Database
    from shared.llm.client import LLMClient

logger = logging.getLogger(__name__)

_WEBSITE_FINDER_PROMPT = "prompts/website_finder.txt"
_INDUSTRY_PROMPT = "prompts/industry_classification.txt"

_URL_RE = re.compile(r"https?://[^\s<>\"'()\[\]]+", re.IGNORECASE)
#: Links of Google's search grounding: they lead to the search, not to the firm.
_GROUNDING_HOSTS = ("vertexaisearch.cloud.google.com",)
#: Website builders on discovery's denylist where a small firm may have its only
#: site, as a subdomain (``musterbau.jimdofree.com``). The website finder accepts
#: such a subdomain; discovery still refuses them.
WEBSITE_BUILDERS = frozenset({"jimdofree.com", "wixsite.com", "wordpress.com",
                              "blogspot.com"})


def website_from_answer(answer: str) -> str | None:
    """The website URL of a website finder answer, or None.

    Only an answer that is one URL counts (trailing punctuation dropped), as
    the prompt asks: a URL inside a sentence ("unavailable – siehe
    https://northdata.de/...") is no answer. Google's grounding redirect
    links and the directories and portals of discovery's denylist
    (``discovery/denylist.json``) are not a firm's website; a firm's own
    subdomain on a website builder (:data:`WEBSITE_BUILDERS`) is.

    Args:
        answer: The model's answer text.
    """
    text = (answer or "").strip().rstrip(".,;:!?")
    if not _URL_RE.fullmatch(text):
        return None
    if any(host in text.lower() for host in _GROUNDING_HOSTS):
        return None
    domain = normalize_domain(text)
    if is_denylisted(domain) and not _site_on_a_builder(text, domain):
        return None
    return text


def _site_on_a_builder(url: str, domain: str) -> bool:
    """True for a firm's subdomain on a website builder, not the builder's own site."""
    if domain not in WEBSITE_BUILDERS:
        return False
    host = (urlsplit(url).hostname or "").lower().removeprefix("www.")
    return host.endswith("." + domain)


# ============================================================================
# CONFIG
# ============================================================================

class EnrichmentMode(Enum):
    """Available enrichment / validation modes."""
    VALIDATORS = "validators"
    CEO_VALIDATE = "ceo_validate"
    CEO_EXTRACT = "ceo_extract"
    CEO_FIX_DIRTY = "ceo_fix_dirty"
    CEO_FIX_QUALITY = "ceo_fix_quality"
    CEO_FIND = "ceo_find"
    CONTACT_FORMS = "contact_forms"
    EMAIL_FIND = "email_find"
    OSM_ID_BACKFILL = "osm_id_backfill"
    WEBSITE_FINDER = "website_finder"
    INDUSTRY_CLASSIFY = "industry_classify"


@dataclass
class EnrichmentConfig:
    """Configuration for a single enrichment run.

    Attributes:
        mode: Which task to execute.
        limit: Max companies to process (0 = all).
        dry_run: If True, validate/analyse but do not write to the database.
        filter_country: ISO country code to process only (e.g. 'DE'). Empty = no filter.
        filter_plz_prefix: PLZ prefix to process only (e.g. '10'). Empty = no filter.
        filter_city: City substring to process only (case-insensitive). Empty = no filter.
        no_country_only: Validators only — skip companies that already have a country tag.
        llm: The process-wide ``shared.llm.client.LLMClient`` (``make_llm``);
            required by the AI modes, optional for the e-mail finder.
        web_search: Website finder only: let the model search Google first
            (grounding; Gemini entries only, paid per search). Chosen per run
            in the UI, off by default and never saved.
        confidence_threshold: Minimum AI confidence to accept a result.
        batch_size: CEO validation batch size (companies per AI request).
        forms_delay: Seconds to wait between contact-form analysis requests.
        enabled_validators: Subset of validator names to run.
            Supported: 'website_presence', 'junk_website', 'country', 'germany'
    """
    mode: EnrichmentMode = EnrichmentMode.VALIDATORS
    limit: int = 0
    dry_run: bool = False
    filter_country: str = ""
    filter_plz_prefix: str = ""
    filter_city: str = ""
    no_country_only: bool = False
    # Validators-tab: country list + overwrite flag
    filter_countries: list = field(default_factory=list)
    filter_industries: list = field(default_factory=list)
    filter_sources: list = field(default_factory=list)
    filter_plz_list: list = field(default_factory=list)
    overwrite: bool = False
    llm: LLMClient | None = None
    web_search: bool = False
    confidence_threshold: float = 0.7
    batch_size: int = 20
    forms_delay: int = 3
    enabled_validators: list = field(default_factory=lambda: [
        "website_presence", "junk_website",
    ])


# ============================================================================
# HELPERS
# ============================================================================

def _parse_db_address(address: str) -> tuple[str, str]:
    """Split a combined address string into (street, housenumber).

    Args:
        address: Value from companies.address, e.g. "Hauptstraße 5" or "Am Markt 10a".

    Returns:
        Tuple of (street_lower, housenumber_lower).  Both empty string if unparseable.
    """
    if not address:
        return ("", "")
    parts = address.strip().rsplit(" ", 1)
    if len(parts) == 2 and re.match(r"^\d", parts[1]):
        return (parts[0].lower(), parts[1].lower())
    return (address.lower(), "")


def _resolve_osm_match(candidates: list, db_address: str):
    """Select the best-matching OSM element from a list of name candidates.

    Args:
        candidates: List of overpy Node/Way objects sharing the same name.
        db_address: Value of companies.address used for disambiguation.

    Returns:
        The single matching element, or None if ambiguous or no match.
    """
    if not candidates:
        return None
    if len(candidates) == 1:
        return candidates[0]
    # Multiple elements share the same name — disambiguate by address
    db_street, db_num = _parse_db_address(db_address or "")
    if not db_street:
        return None  # No address available — cannot disambiguate safely
    addr_matches = [
        el for el in candidates
        if el.tags.get("addr:street", "").lower() == db_street
        and el.tags.get("addr:housenumber", "").lower() == db_num
    ]
    return addr_matches[0] if len(addr_matches) == 1 else None


def _extract_osm_fields(el) -> dict:
    """Extract enrichment fields from a matched OSM element.

    Args:
        el: overpy Node or Way object with a .tags dict and .id attribute.

    Returns:
        Dict with keys: country, city, phone, website, email, industry.
        Values are None when the tag is absent.
    """
    from workers.osm_import_worker import _clean_phone, _normalize_url

    tags = el.tags

    raw_country = tags.get("addr:country", "").strip()
    country = raw_country.upper()[:2] if raw_country else None

    city = tags.get("addr:city") or None
    phone = _clean_phone(tags.get("phone") or tags.get("contact:phone") or "")
    website = _normalize_url(tags.get("website") or tags.get("contact:website") or "")
    email = tags.get("email") or tags.get("contact:email") or None

    industry = None
    for key, prefix in [
        ("shop",     "Einzelhandel"),
        ("office",   "Büro"),
        ("craft",    "Handwerk"),
        ("amenity",  "Dienstleistung"),
        ("tourism",  "Tourismus"),
        ("leisure",  "Sport"),
        ("man_made", "Industrie"),
    ]:
        val = tags.get(key)
        if val:
            industry = f"{prefix}: {val}"
            break

    return {
        "country":  country,
        "city":     city,
        "phone":    phone,
        "website":  website,
        "email":    email,
        "industry": industry,
    }


# ============================================================================
# WORKER
# ============================================================================

class EnrichmentWorker(QThread):
    """Background worker for database enrichment and validation tasks.

    All database writes happen in the worker thread.
    Communicates with UI exclusively via Qt signals.

    Signals:
        progress(current, total): Emitted after each company is processed.
        log_line(message): Human-readable status line for the UI log.
        stats_updated(stats_dict): Partial statistics update (emitted periodically).
        finished_stats(stats_dict): Final statistics when the run completes or
            stops. Deliberately NOT named ``finished`` — that would shadow the
            built-in ``QThread.finished`` used by the UI for safe disposal.
    """

    progress = pyqtSignal(int, int)
    log_line = pyqtSignal(str)
    stats_updated = pyqtSignal(dict)
    finished_stats = pyqtSignal(dict)

    def __init__(self, config: EnrichmentConfig, db_manager) -> None:
        """Initialise the worker.

        Args:
            config: Settings for this enrichment run.
            db_manager: The app's ``Database`` (GUI thread). Only its settings
                are used: ``run()`` opens a connection of its own.
        """
        super().__init__()
        self._config = config
        self._shared_db = db_manager
        # The run's own connection, set while run() works.
        self._db: Database | None = None
        self._running = True
        # The LLM client's waits end on Stop.
        self._gate = Gate(lambda: not self._running)
        # The running mode's counters, for the stats when the AI ends the run.
        self._stats: dict = {}

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def stop(self) -> None:
        """Request graceful stop after the current company finishes."""
        self._running = False

    def _sleep(self, seconds: float) -> None:
        """Interruptible sleep — wakes every 200 ms to check _running."""
        deadline = time.monotonic() + seconds
        while self._running and time.monotonic() < deadline:
            time.sleep(min(0.2, deadline - time.monotonic()))

    # ------------------------------------------------------------------
    # QThread entry point
    # ------------------------------------------------------------------

    def run(self) -> None:
        """Run the configured mode on a DB connection of this thread's own.

        Without one the run does not start: the GUI thread's
        connection must not be used from here, so nothing is read, written
        or asked of the AI.
        """
        handler = self._handlers().get(self._config.mode)
        if handler is None:
            self._log(f"Unknown mode: {self._config.mode}")
            return
        try:
            own = WorkerBase.open_own_db(self._shared_db)
        except OwnConnectionError as exc:
            self._not_started(exc)
            return
        self._db = own
        try:
            self._run_handler(handler)
        finally:
            own.disconnect()
            self._db = None

    @property
    def _own_db(self) -> Database:
        """The run's own connection, for the mode handlers.

        Raises:
            RuntimeError: Outside :meth:`run` there is none.
        """
        if self._db is None:
            raise RuntimeError("EnrichmentWorker has no DB connection outside run()")
        return self._db

    def _handlers(self) -> dict[EnrichmentMode, Callable[[], None]]:
        """The task of each mode."""
        return {
            EnrichmentMode.VALIDATORS: self._run_validators,
            EnrichmentMode.CEO_VALIDATE: self._run_ceo_validate,
            EnrichmentMode.CEO_EXTRACT: self._run_ceo_extract,
            EnrichmentMode.CEO_FIX_DIRTY: self._run_ceo_fix_dirty,
            EnrichmentMode.CEO_FIX_QUALITY: self._run_ceo_fix_quality,
            EnrichmentMode.CEO_FIND: self._run_ceo_find,
            EnrichmentMode.CONTACT_FORMS: self._run_contact_forms,
            EnrichmentMode.EMAIL_FIND: self._run_email_find,
            EnrichmentMode.OSM_ID_BACKFILL: self._run_osm_id_backfill,
            EnrichmentMode.WEBSITE_FINDER: self._run_website_finder,
            EnrichmentMode.INDUSTRY_CLASSIFY: self._run_industry_classify,
        }

    def _run_handler(self, handler: Callable[[], None]) -> None:
        """Run *handler*; end the run when no AI entry can answer.

        Args:
            handler: The mode's task, from :meth:`_handlers`.
        """
        if self._config.llm is not None:
            # A key or model fixed since the last run is tried again.
            self._config.llm.entries.reprobe()
        try:
            handler()
        except Exception as exc:
            if no_answer_now(exc):
                self._stopped_for_the_ai(exc)
                return
            logger.exception("EnrichmentWorker crashed")
            self._log(f"[ERROR] {exc}")
            self.finished_stats.emit({"error": str(exc)})

    def _not_started(self, exc: OwnConnectionError) -> None:
        """End the run before it starts: no DB connection of its own.

        Args:
            exc: Why the connection could not be opened.
        """
        logger.warning(f"AI Enricher not started, no own DB connection: {exc}")
        text = tr(K.enrichment.not_started_no_own_db, error=str(exc))
        self._log(text)
        self.finished_stats.emit({"error": text})

    def _stopped_for_the_ai(self, exc: LLMError) -> None:
        """End the run because no AI entry can answer, or on Stop in an AI wait.

        The firm being processed and the rest are not touched: they keep their
        data for the next start.

        Args:
            exc: ``AllEntriesOut``, a ``STALLED`` or a ``STOPPED`` error.
        """
        text = enrichment_stop_text(exc)
        logger.warning(f"AI Enricher ended, no AI answer: {exc.db_message}")
        self._log(text)
        stats = dict(self._stats)
        if exc.kind is not ErrorKind.STOPPED:
            stats["error"] = text
        self.finished_stats.emit(stats)

    def _stopped_for_the_search(self, exc: LLMError) -> None:
        """End the website finder: the daily Google search quota is used up.

        The entry stays in the AI list for every other task; only the search
        must wait for the reset.
        """
        text = tr(K.enrichment.website_finder_search_quota_day, time=search_reset_time())
        logger.warning(f"Website finder ended, search quota: {exc.db_message}")
        self._log(text)
        self.finished_stats.emit({**self._stats, "error": text})

    # ------------------------------------------------------------------
    # VALIDATORS
    # ------------------------------------------------------------------

    def _run_validators(self) -> None:
        """Run the company validator pipeline and write results to the DB."""
        from validators.junk_website_validator import JunkWebsiteValidator

        enabled = set(self._config.enabled_validators)

        all_validators = []
        if "junk_website" in enabled:
            all_validators.append(JunkWebsiteValidator())

        companies = self._own_db.enrichment.get_companies_for_enrichment_validation(
            filter_countries=self._config.filter_countries or None,
            overwrite=self._config.overwrite,
        )

        total = len(companies)
        stats = {"excluded": 0, "reset": 0, "passed": 0, "propagated": 0, "total": total}
        self._log(
            f"Loaded {total} unique websites "
            f"({'overwrite' if self._config.overwrite else 'skip processed'}, "
            f"countries={self._config.filter_countries or 'all'})"
        )
        self.stats_updated.emit(dict(stats))

        for idx, company in enumerate(companies, 1):
            if not self._running:
                self._log("Stopped by user.")
                break

            website = company.get("website", "")
            excluded = False
            for validator in all_validators:
                result = validator.validate(company)

                if result.exclude:
                    stats["excluded"] += 1
                    if not self._config.dry_run:
                        if isinstance(validator, JunkWebsiteValidator):
                            count = self._own_db.enrichment.set_junk_website_by_website(website)
                            if count > 1:
                                stats["propagated"] += count - 1
                                self._log(
                                    f"  → propagated junk flag to {count - 1} sibling(s)"
                                )
                        else:
                            self._own_db.enrichment.set_company_junk_website(company["id"])
                    self._log(
                        f"EXCLUDE [{validator.__class__.__name__}] "
                        f"{company.get('name', '?')}: {result.reason}"
                    )
                    excluded = True
                    break

                # Overwrite mode: if website was previously junk but now passes → reset
                if (
                    self._config.overwrite
                    and isinstance(validator, JunkWebsiteValidator)
                    and company.get("junk_website")
                    and not self._config.dry_run
                ):
                    count = self._own_db.enrichment.reset_junk_website_by_website(website)
                    stats["reset"] += 1
                    if count > 1:
                        stats["propagated"] += count - 1
                    self._log(
                        f"RESET junk_website → 0: {company.get('name', '?')}"
                        + (f" (+ {count - 1} siblings)" if count > 1 else "")
                    )

            if not excluded:
                stats["passed"] += 1

            self.progress.emit(idx, total)
            if idx % 500 == 0:
                self.stats_updated.emit(dict(stats))

        dry_suffix = "  [DRY RUN]" if self._config.dry_run else ""
        self._log(
            f"Done. excluded={stats['excluded']}  "
            f"reset={stats['reset']}  "
            f"passed={stats['passed']}  "
            f"propagated={stats['propagated']}{dry_suffix}"
        )
        self.finished_stats.emit(stats)

    # ------------------------------------------------------------------
    # CEO VALIDATE
    # ------------------------------------------------------------------

    def _run_ceo_validate(self) -> None:
        """Validate existing CEO names via the AI (batch mode)."""
        client = self._ceo_client()
        if client is None:
            return
        from shared.paths import get_resource_path
        from enrichment.ceo_gemini_client import load_prompt
        prompt = load_prompt(str(get_resource_path("prompts/ceo_validation.txt")))

        companies = self._own_db.enrichment.get_companies_for_ceo_validation(
            limit=self._config.limit,
            country=self._config.filter_country,
            plz_prefix=self._config.filter_plz_prefix,
            city=self._config.filter_city,
            filter_plz_list=self._config.filter_plz_list or None,
        )
        total = len(companies)
        stats = self._stats = {"valid": 0, "invalid": 0, "low_confidence": 0, "errors": 0,
                               "dropped": 0, "total": total}
        self._log(f"Loaded {total} companies for CEO validation")

        batch_size = self._config.batch_size
        processed = 0

        for batch_start in range(0, total, batch_size):
            if not self._running:
                self._log("Stopped by user.")
                break

            batch = companies[batch_start: batch_start + batch_size]

            try:
                results = client.validate_ceo_names_batch(batch, prompt)
                for result in results:
                    if result.confidence < self._config.confidence_threshold:
                        stats["low_confidence"] += 1
                    elif result.valid:
                        if not self._config.dry_run:
                            self._own_db.enrichment.update_company_ceo(
                                result.id, result.ceo_name, result.ceo_gender
                            )
                        stats["valid"] += 1
                    else:
                        if not self._config.dry_run:
                            self._own_db.enrichment.update_company_ceo(result.id, None, None)
                        stats["invalid"] += 1
            except Exception as exc:
                if no_answer_now(exc):
                    raise
                logger.error(f"Batch failed: {exc}")
                stats["errors"] += len(batch)

            processed += len(batch)
            stats["dropped"] = client.dropped  # answers for others, rewritten names
            self.progress.emit(processed, total)
            self._log(
                f"Progress {processed}/{total} — "
                f"valid={stats['valid']} invalid={stats['invalid']} "
                f"low_conf={stats['low_confidence']} dropped={stats['dropped']}"
            )
            if processed < total:
                self._sleep(4)  # 15 RPM rate limit

        self.finished_stats.emit(stats)

    # ------------------------------------------------------------------
    # CEO EXTRACT
    # ------------------------------------------------------------------

    def _run_ceo_extract(self) -> None:
        """Extract CEO names from impressum pages via the AI (one per request)."""
        client = self._ceo_client()
        if client is None:
            return
        from shared.paths import get_resource_path
        from enrichment.ceo_gemini_client import load_prompt
        from enrichment.impressum_fetcher import WebsiteFetcher

        prompt = load_prompt(str(get_resource_path("prompts/ceo_extraction.txt")))
        fetcher = WebsiteFetcher(timeout=30)

        companies = self._own_db.enrichment.get_companies_for_ceo_extraction(
            limit=self._config.limit,
            country=self._config.filter_country,
            plz_prefix=self._config.filter_plz_prefix,
            city=self._config.filter_city,
            filter_plz_list=self._config.filter_plz_list or None,
        )
        total = len(companies)
        stats = self._stats = {"found": 0, "not_found": 0, "fetch_failed": 0,
                               "low_confidence": 0, "errors": 0, "total": total}
        self._log(f"Loaded {total} companies for CEO extraction")

        for idx, company in enumerate(companies, 1):
            if not self._running:
                self._log("Stopped by user.")
                break

            company_id = company["id"]
            impressum_url = company.get("impressum_url", "")

            impressum_text = fetcher.fetch_impressum(impressum_url)
            if not impressum_text:
                stats["fetch_failed"] += 1
                if not self._config.dry_run:
                    self._own_db.enrichment.update_company_ceo(company_id, "unavailable", None)
                self.progress.emit(idx, total)
                continue

            try:
                result = client.extract_ceo_from_impressum(company_id, impressum_text, prompt)

                if result.confidence < self._config.confidence_threshold:
                    stats["low_confidence"] += 1
                elif result.found:
                    if not self._config.dry_run:
                        self._own_db.enrichment.update_company_ceo(
                            company_id, result.ceo_name, result.ceo_gender
                        )
                    self._log(
                        f"[{idx}/{total}] Found: {result.ceo_name} ({result.ceo_gender}) "
                        f"— conf={result.confidence:.2f}"
                    )
                    stats["found"] += 1
                else:
                    if not self._config.dry_run:
                        self._own_db.enrichment.update_company_ceo(company_id, "unavailable", None)
                    stats["not_found"] += 1

            except Exception as exc:
                if no_answer_now(exc):
                    raise
                logger.error(f"Extraction failed for company {company_id}: {exc}")
                stats["errors"] += 1

            self.progress.emit(idx, total)

            if idx % 100 == 0:
                self.stats_updated.emit(dict(stats))
                self._log(
                    f"Progress {idx}/{total} — found={stats['found']} "
                    f"not_found={stats['not_found']} fetch_failed={stats['fetch_failed']}"
                )

        self.finished_stats.emit(stats)

    # ------------------------------------------------------------------
    # CEO FIX DIRTY
    # ------------------------------------------------------------------

    def _run_ceo_fix_dirty(self) -> None:
        """Fix CEO names containing newlines or extra text via the AI."""
        client = self._ceo_client()
        if client is None:
            return
        from shared.paths import get_resource_path
        from enrichment.ceo_gemini_client import load_prompt

        prompt = load_prompt(str(get_resource_path("prompts/ceo_validation.txt")))

        # Find companies with dirty names (newlines / carriage returns)
        companies_raw = self._own_db.enrichment.get_companies_for_ceo_validation(
            limit=self._config.limit,
            country=self._config.filter_country,
            plz_prefix=self._config.filter_plz_prefix,
            city=self._config.filter_city,
        )
        companies = [
            c for c in companies_raw
            if c.get("ceo_name") and ("\n" in c["ceo_name"] or "\r" in c["ceo_name"])
        ]

        total = len(companies)
        stats = self._stats = {"fixed": 0, "still_dirty": 0, "made_invalid": 0, "errors": 0,
                               "dropped": 0, "total": total}
        self._log(f"Found {total} companies with dirty CEO names")

        batch_size = self._config.batch_size
        processed = 0

        for batch_start in range(0, total, batch_size):
            if not self._running:
                self._log("Stopped by user.")
                break

            batch = companies[batch_start: batch_start + batch_size]

            try:
                results = client.validate_ceo_names_batch(batch, prompt)
                for result in results:
                    if result.ceo_name and "\n" not in result.ceo_name:
                        if not self._config.dry_run:
                            self._own_db.enrichment.update_company_ceo(
                                result.id, result.ceo_name, result.ceo_gender
                            )
                        stats["fixed"] += 1
                    elif not result.valid:
                        if not self._config.dry_run:
                            self._own_db.enrichment.update_company_ceo(result.id, None, None)
                        stats["made_invalid"] += 1
                    else:
                        stats["still_dirty"] += 1
            except Exception as exc:
                if no_answer_now(exc):
                    raise
                logger.error(f"Batch failed: {exc}")
                stats["errors"] += len(batch)

            processed += len(batch)
            self.progress.emit(processed, total)
            if processed < total:
                self._sleep(4)

        stats["dropped"] = client.dropped
        self._log(
            f"Done. fixed={stats['fixed']} still_dirty={stats['still_dirty']} "
            f"made_invalid={stats['made_invalid']} dropped={stats['dropped']}"
        )
        self.finished_stats.emit(stats)

    # ------------------------------------------------------------------
    # CEO FIX QUALITY
    # ------------------------------------------------------------------

    def _run_ceo_fix_quality(self) -> None:
        """Fix CEO quality issues (missing gender, short first word, bad capitalisation)."""
        client = self._ceo_client()
        if client is None:
            return
        from shared.paths import get_resource_path
        from enrichment.ceo_gemini_client import load_prompt

        prompt = load_prompt(str(get_resource_path("prompts/ceo_validation.txt")))

        companies_raw = self._own_db.enrichment.get_companies_for_ceo_validation(
            limit=self._config.limit,
            country=self._config.filter_country,
            plz_prefix=self._config.filter_plz_prefix,
            city=self._config.filter_city,
        )

        def _has_quality_issue(company: dict) -> bool:
            name = (company.get("ceo_name") or "").strip()
            if not name or " " not in name:
                return False
            words = name.split()
            if not company.get("ceo_gender"):
                return True
            if len(words[0]) <= 3:
                return True
            if words[0] and words[0][0] != words[0][0].upper():
                return True
            if len(words) >= 2 and words[1] and words[1][0] != words[1][0].upper():
                return True
            return False

        companies = [c for c in companies_raw if _has_quality_issue(c)]
        total = len(companies)
        stats = self._stats = {"fixed": 0, "made_invalid": 0, "errors": 0, "dropped": 0,
                               "total": total}
        self._log(f"Found {total} companies with CEO quality issues")

        batch_size = self._config.batch_size
        processed = 0

        for batch_start in range(0, total, batch_size):
            if not self._running:
                self._log("Stopped by user.")
                break

            batch = companies[batch_start: batch_start + batch_size]

            try:
                results = client.validate_ceo_names_batch(batch, prompt)
                for result in results:
                    if result.valid and result.ceo_name:
                        if not self._config.dry_run:
                            self._own_db.enrichment.update_company_ceo(
                                result.id, result.ceo_name, result.ceo_gender
                            )
                        stats["fixed"] += 1
                    else:
                        if not self._config.dry_run:
                            self._own_db.enrichment.update_company_ceo(result.id, None, None)
                        stats["made_invalid"] += 1
            except Exception as exc:
                if no_answer_now(exc):
                    raise
                logger.error(f"Batch failed: {exc}")
                stats["errors"] += len(batch)

            processed += len(batch)
            self.progress.emit(processed, total)
            if processed < total:
                self._sleep(4)

        stats["dropped"] = client.dropped
        self._log(f"Done. fixed={stats['fixed']} made_invalid={stats['made_invalid']} "
                  f"dropped={stats['dropped']}")
        self.finished_stats.emit(stats)

    # ------------------------------------------------------------------
    # CONTACT FORMS
    # ------------------------------------------------------------------

    def _run_contact_forms(self) -> None:
        """Analyse company websites for contact forms and write results to DB."""
        if not self._llm_ready():
            return
        from enrichment.contact_form_analyzer import ContactFormAnalyzer

        analyzer = ContactFormAnalyzer(llm=self._config.llm)
        analyzer.on_status = self._log
        analyzer.gate = self._gate
        analyzer.on_event = self._on_llm_event

        limit = self._config.limit if self._config.limit > 0 else 999_999
        companies = self._own_db.forms.get_companies_for_forms_preparer(
            limit,
            overwrite=self._config.overwrite,
            filter_countries=self._config.filter_countries or None,
            filter_industries=self._config.filter_industries or None,
        )

        total = len(companies)
        stats = self._stats = {"ready": 0, "none": 0, "captcha": 0, "js_only": 0, "error": 0,
                               "propagated": 0, "total": total}
        self._log(f"Loaded {total} unique websites for contact form analysis")

        for idx, company in enumerate(companies, 1):
            if not self._running:
                self._log("Stopped by user.")
                break

            website = company.get("website", "")
            name = company.get("name", "?")
            self._log(f"[{idx}/{total}] {name} — {website}")

            try:
                result: dict[str, Any] = analyzer.analyze(website, firm=name)
            except Exception as exc:
                if no_answer_now(exc):
                    raise
                logger.error(f"Analyzer raised for {name}: {exc}")
                result = {
                    "status": "error", "contact_page_url": None,
                    "form_action": None, "form_method": "POST",
                    "form_fields": {}, "has_captcha": False,
                    "is_js_only": False, "prepared_at": None, "error": str(exc),
                }

            status = result.get("status", "error")
            self._log(f"  → {status}")
            stats[status] = stats.get(status, 0) + 1

            if not self._config.dry_run:
                try:
                    count = self._own_db.forms.upsert_contact_form_for_website(
                        website=website,
                        data={**result, "website": website},
                    )
                    if count > 1:
                        stats["propagated"] += count - 1
                        self._log(f"  → propagated to {count - 1} sibling(s) with same website")
                except Exception as exc:
                    logger.error(f"upsert_contact_form_for_website failed for {name}: {exc}")

            self.progress.emit(idx, total)

            if idx < total and self._config.forms_delay > 0:
                self._sleep(self._config.forms_delay)

        self._log(
            f"Done. ready={stats['ready']} none={stats['none']} "
            f"captcha={stats['captcha']} js_only={stats['js_only']} "
            f"error={stats['error']} propagated={stats['propagated']}"
        )
        self.finished_stats.emit(stats)

    # ------------------------------------------------------------------
    # CEO FIND (Homepage → Team/About page → Extract CEO)
    # ------------------------------------------------------------------

    def _run_ceo_find(self) -> None:
        """Find CEO from company websites via homepage → team/about page pipeline."""
        if not self._llm_ready():
            return
        from enrichment.ceo_finder import CeoFinder

        finder = CeoFinder(self._config.llm, self._gate, self._on_llm_event)
        finder.on_status = self._log

        companies = self._own_db.enrichment.get_companies_for_ceo_finding(
            limit=self._config.limit,
            country=self._config.filter_country,
            plz_prefix=self._config.filter_plz_prefix,
            city=self._config.filter_city,
            overwrite=self._config.overwrite,
            filter_industry_tags=self._config.filter_industries or None,
            filter_plz_list=self._config.filter_plz_list or None,
            filter_source_tags=self._config.filter_sources or None,
        )
        total = len(companies)
        stats = self._stats = {
            "found": 0, "not_found": 0, "fetch_failed": 0,
            "low_confidence": 0, "errors": 0, "propagated": 0, "total": total,
        }
        self._log(f"Loaded {total} unique websites for CEO finding")

        for idx, company in enumerate(companies, 1):
            if not self._running:
                self._log("Stopped by user.")
                break

            name = company.get("name", "?")
            website = company.get("website", "")
            self._log(f"[{idx}/{total}] {name} — {website}")

            try:
                result = finder.find(website, firm=name)
            except Exception as exc:
                if no_answer_now(exc):
                    raise
                logger.error(f"CeoFinder raised for {name}: {exc}")
                stats["errors"] += 1
                self.progress.emit(idx, total)
                continue

            if result.get("error") and not result.get("found"):
                stats["fetch_failed"] += 1
                self._log(f"  → fetch error: {result['error']}")
            elif not result.get("found"):
                stats["not_found"] += 1
                self._log("  → not found")
            elif result.get("confidence", 0) < self._config.confidence_threshold:
                stats["low_confidence"] += 1
                self._log(
                    f"  → low confidence ({result['confidence']:.2f}): "
                    f"{result.get('ceo_name')}"
                )
            else:
                if not self._config.dry_run:
                    count = self._own_db.enrichment.update_ceo_by_website(
                        website,
                        result["ceo_name"],
                        result.get("ceo_gender"),
                    )
                    if count > 1:
                        stats["propagated"] += count - 1
                        self._log(f"  → propagated to {count - 1} sibling(s) with same website")
                self._log(
                    f"  → {result['ceo_name']} ({result.get('ceo_gender')}) "
                    f"conf={result['confidence']:.2f}"
                )
                stats["found"] += 1

            self.progress.emit(idx, total)
            if idx % 50 == 0:
                self.stats_updated.emit(dict(stats))

        self._log(
            f"Done. found={stats['found']} not_found={stats['not_found']} "
            f"fetch_failed={stats['fetch_failed']} low_conf={stats['low_confidence']} "
            f"errors={stats['errors']} propagated={stats['propagated']}"
        )
        self.finished_stats.emit(stats)

    # ------------------------------------------------------------------
    # EMAIL FIND (Homepage regex → Contact page regex)
    # ------------------------------------------------------------------

    def _run_email_find(self) -> None:
        """Find contact emails from company websites via regex + optional AI."""
        from enrichment.email_finder import EmailFinder

        finder = EmailFinder(self._config.llm, self._gate, self._on_llm_event)
        finder.on_status = self._log

        companies = self._own_db.enrichment.get_companies_for_email_finding(
            limit=self._config.limit,
            country=self._config.filter_country,
            plz_prefix=self._config.filter_plz_prefix,
            city=self._config.filter_city,
            overwrite=self._config.overwrite,
            filter_industry_tags=self._config.filter_industries or None,
            filter_plz_list=self._config.filter_plz_list or None,
            filter_source_tags=self._config.filter_sources or None,
        )
        total = len(companies)
        stats = self._stats = {
            "found": 0, "not_found": 0, "fetch_failed": 0,
            "errors": 0, "propagated": 0, "total": total,
        }
        self._log(f"Loaded {total} unique websites for email finding")

        for idx, company in enumerate(companies, 1):
            if not self._running:
                self._log("Stopped by user.")
                break

            name = company.get("name", "?")
            website = company.get("website", "")
            self._log(f"[{idx}/{total}] {name} — {website}")

            try:
                result = finder.find(website, firm=name)
            except Exception as exc:
                if no_answer_now(exc):
                    raise
                logger.error(f"EmailFinder raised for {name}: {exc}")
                stats["errors"] += 1
                self.progress.emit(idx, total)
                continue

            if result.get("error"):
                stats["fetch_failed"] += 1
                self._log(f"  → fetch error: {result['error']}")
            elif result.get("email"):
                if not self._config.dry_run:
                    count = self._own_db.enrichment.update_email_by_website(website, result["email"])
                    if count > 1:
                        stats["propagated"] += count - 1
                        self._log(f"  → propagated to {count - 1} sibling(s) with same website")
                self._log(f"  → {result['email']} (from {result.get('source_url', '?')})")
                stats["found"] += 1
            else:
                stats["not_found"] += 1
                self._log("  → not found")

            self.progress.emit(idx, total)
            if idx % 100 == 0:
                self.stats_updated.emit(dict(stats))

        self._log(
            f"Done. found={stats['found']} not_found={stats['not_found']} "
            f"fetch_failed={stats['fetch_failed']} errors={stats['errors']} "
            f"propagated={stats['propagated']}"
        )
        self.finished_stats.emit(stats)

    # ------------------------------------------------------------------
    # OSM ID BACKFILL — progress helpers
    # ------------------------------------------------------------------

    _BACKFILL_PROGRESS_FILE: Path = (
        Path(tempfile.gettempdir()) / "lcp_osm_backfill_progress.json"
    )

    def _load_backfill_progress(self) -> set[str]:
        """Return set of PLZ codes already completed in a previous run."""
        try:
            data = json.loads(self._BACKFILL_PROGRESS_FILE.read_text(encoding="utf-8"))
            return set(data.get("done_plz", []))
        except Exception:
            return set()

    def _save_backfill_progress(self, done_plz: set[str]) -> None:
        """Persist the set of completed PLZ codes to disk."""
        try:
            self._BACKFILL_PROGRESS_FILE.write_text(
                json.dumps({"done_plz": sorted(done_plz)}, ensure_ascii=False),
                encoding="utf-8",
            )
        except Exception as exc:
            logger.warning(f"Could not save backfill progress: {exc}")

    def _clear_backfill_progress(self) -> None:
        """Delete the progress file after a complete run."""
        try:
            self._BACKFILL_PROGRESS_FILE.unlink(missing_ok=True)
        except Exception:
            pass

    # ------------------------------------------------------------------
    # OSM ID BACKFILL
    # ------------------------------------------------------------------

    def _run_osm_id_backfill(self) -> None:
        """Query Overpass for each PLZ in the DB and backfill osm_id where missing.

        Fetches all companies where source='osm' and osm_id IS NULL, groups them
        by PLZ, then for each PLZ runs an Overpass query and matches results by
        name (case-insensitive exact match).  Matched companies get their osm_id
        updated in the database.
        """
        try:
            import overpy as overpy_module
        except ImportError:
            self._log("❌ overpy not installed — cannot backfill OSM IDs.")
            self.finished_stats.emit({"matched": 0, "unmatched": 0, "errors": 1})
            return

        # ── 1. Load companies that need backfilling ───────────────────
        companies = self._own_db.companies.get_companies_without_osm_id()
        if not companies:
            self._log("✓ No companies without osm_id found.")
            self.finished_stats.emit({"matched": 0, "unmatched": 0, "errors": 0})
            return

        # Group by PLZ — skip records without PLZ (can't query Overpass)
        by_plz: dict[str, list[dict]] = {}
        for row in companies:
            plz = (row.get("plz") or "").strip()
            if plz:
                by_plz.setdefault(plz, []).append(row)

        # Resume: skip PLZ codes already processed in a previous (interrupted) run
        done_plz: set[str] = self._load_backfill_progress()
        if done_plz:
            skipped_count = sum(1 for p in by_plz if p in done_plz)
            by_plz = {p: rows for p, rows in by_plz.items() if p not in done_plz}
            self._log(
                f"▶ Resuming — skipping {skipped_count} already-done PLZ groups. "
                f"Remaining: {len(by_plz)}"
            )

        total_plz = len(by_plz)
        self._log(
            f"Companies to backfill: {len(companies)}  |  PLZ groups: {total_plz}"
        )
        self.progress.emit(0, total_plz)

        stats = {"matched": 0, "unmatched": 0, "errors": 0}
        _SERVERS = [
            "https://overpass-api.de/api/interpreter",           # main, Germany
            "https://overpass.private.coffee/api/interpreter",   # EU, no rate limit
            "https://overpass.openstreetmap.fr/api/interpreter", # France
            "https://overpass.nchc.org.tw/api/interpreter",      # Taiwan, global
            "https://maps.mail.ru/osm/tools/overpass/api/interpreter",  # VK Maps Russia
            "https://overpass.openstreetmap.ru/api/interpreter", # Russia
        ]
        server_idx = 0
        api = overpy_module.Overpass(url=_SERVERS[server_idx])

        for plz_idx, (plz, rows) in enumerate(by_plz.items(), start=1):
            if not self._running:
                break

            # Build a simple Overpass query for all companies in this PLZ
            query = (
                f'[out:json][timeout:30];\n'
                f'(\n'
                f'  node["name"]["addr:postcode"="{plz}"];\n'
                f'  way["name"]["addr:postcode"="{plz}"];\n'
                f');\n'
                f'out body;'
            )

            # Fetch from Overpass — rotate servers on error, wait only after full round
            result = None
            attempts_this_round = 0
            while result is None and self._running:
                try:
                    api.url = _SERVERS[server_idx]
                    result = api.query(query)
                except Exception as exc:
                    self._log(f"  ⚠ {_SERVERS[server_idx]} failed for PLZ {plz}: {exc}")
                    server_idx = (server_idx + 1) % len(_SERVERS)
                    api.url = _SERVERS[server_idx]
                    attempts_this_round += 1
                    if attempts_this_round >= len(_SERVERS):
                        self._log(f"  ⏳ All servers busy — waiting 15s before retry PLZ {plz}…")
                        self._sleep(15)
                        attempts_this_round = 0

            if result is None:
                # Only happens when user pressed Stop
                break

            # Build name→list[element] map (handles duplicate names in same PLZ)
            osm_name_map: dict[str, list] = {}
            for el in list(getattr(result, "nodes", [])) + list(getattr(result, "ways", [])):
                name = el.tags.get("name", "").strip()
                if name:
                    osm_name_map.setdefault(name.lower(), []).append(el)

            # Match DB rows — disambiguate by address when multiple candidates share a name
            matched_count = 0
            for row in rows:
                db_name = (row.get("name") or "").strip()
                candidates = osm_name_map.get(db_name.lower(), [])
                el = _resolve_osm_match(candidates, row.get("address") or "")
                if el is not None:
                    try:
                        self._own_db.companies.set_company_osm_id(row["id"], el.id)
                        self._own_db.companies.update_company_from_osm_match(
                            row["id"], _extract_osm_fields(el)
                        )
                        stats["matched"] += 1
                        matched_count += 1
                    except Exception as exc:
                        # Safety net: rollback aborted transaction and continue
                        try:
                            self._own_db.connection.rollback()
                        except Exception:
                            pass
                        if "unique" in str(exc).lower():
                            stats["unmatched"] += 1
                        else:
                            logger.warning(f"osm backfill DB error for row {row['id']}: {exc}")
                            stats["errors"] += 1
                else:
                    stats["unmatched"] += 1

            self._log(
                f"  PLZ {plz}: {len(rows)} companies — matched {matched_count}"
            )
            done_plz.add(plz)
            self._save_backfill_progress(done_plz)
            self.stats_updated.emit(dict(stats))
            self.progress.emit(plz_idx, total_plz)
            self._sleep(1)  # Be polite to Overpass

        if self._running:
            # Full run completed — clear progress so next run starts fresh
            self._clear_backfill_progress()

        self._log(
            f"Done. Matched: {stats['matched']}  "
            f"Unmatched: {stats['unmatched']}  "
            f"Errors: {stats['errors']}"
        )
        self.finished_stats.emit(stats)

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def _run_website_finder(self) -> None:
        """Find missing company websites by name and location.

        Asks the AI with ``prompts/website_finder.txt`` for every company without
        a website and stores an answer that is one URL (:func:`website_from_answer`).
        By default the model answers from its own knowledge over the common entry
        list; with ``EnrichmentConfig.web_search`` it searches Google first
        (Gemini entries only), and the used-up daily search quota ends the run.
        """
        web_search = self._config.web_search
        if not self._llm_ready() or not self._prompt_exists(_WEBSITE_FINDER_PROMPT):
            return
        companies = self._own_db.companies.get_companies_without_website(
            limit=self._config.limit if self._config.limit > 0 else 0
        )
        total = len(companies)
        stats = self._stats = {"found": 0, "unavailable": 0, "errors": 0, "total": total}
        self._log(f"Loaded {total} companies without website")

        for idx, company in enumerate(companies, 1):
            if not self._running:
                self._log("Stopped by user.")
                break
            name = company.get("name") or ""
            city = company.get("city") or ""
            self._log(f"[{idx}/{total}] {name} ({city})")
            values = {"name": name, "city": city, "country": company.get("country") or ""}
            try:
                url = self._find_website(values, web_search)
            except Exception as exc:
                if no_answer_now(exc):
                    raise
                if (web_search and isinstance(exc, LLMError)
                        and exc.kind is ErrorKind.SEARCH_QUOTA):
                    self._stopped_for_the_search(exc)
                    return
                logger.error(f"Website finder failed for {name}: {exc}")
                stats["errors"] += 1
            else:
                self._store_website(company, url, stats)
            self.progress.emit(idx, total)
            if idx % 50 == 0:
                self.stats_updated.emit(dict(stats))

        self._log(
            f"Done. found={stats['found']} unavailable={stats['unavailable']} "
            f"errors={stats['errors']}"
        )
        self.finished_stats.emit(stats)

    def _find_website(self, values: dict[str, str], web_search: bool) -> str | None:
        """Ask the AI for one firm's website; the URL its answer names, if any.

        The firm's public name and city are what the search is for: the
        privacy filter leaves them (``Policy.NONE``).

        Raises:
            LLMError: See :mod:`shared.llm.retry`.
        """
        return website_from_answer(
            self._ask(_WEBSITE_FINDER_PROMPT, values, Policy.NONE, web_search=web_search))

    def _store_website(self, company: dict, url: str | None, stats: dict) -> None:
        """Write a found website (not in a dry run) and count the company.

        Args:
            company: The company row.
            url: The website, or None when the answer had none.
            stats: The run's counters.
        """
        if not url:
            stats["unavailable"] += 1
            return
        if not self._config.dry_run:
            self._own_db.companies.update_company_website(company["id"], url)
        self._log(f"  → {url}")
        stats["found"] += 1

    def _run_industry_classify(self) -> None:
        """Classify company industry from website homepage via the AI.

        Fetches the homepage text for each company and asks the AI for JSON
        with ``category`` and ``subcategory`` (always in German), constrained
        to the canonical taxonomy by the answer schema.
        """
        if not self._llm_ready() or not self._prompt_exists(_INDUSTRY_PROMPT):
            return
        from shared.industry_taxonomy import build_classification_guide

        companies = self._own_db.enrichment.get_companies_for_industry_enrichment(
            limit=self._config.limit if self._config.limit > 0 else 0,
            country=self._config.filter_country,
            plz_prefix=self._config.filter_plz_prefix,
            city=self._config.filter_city,
            overwrite=self._config.overwrite,
            filter_industry_tags=self._config.filter_industries or None,
            filter_source_tags=self._config.filter_sources or None,
            filter_plz_list=self._config.filter_plz_list or None,
        )
        total = len(companies)
        stats = self._stats = {"classified": 0, "fetch_failed": 0, "parse_failed": 0,
                               "errors": 0, "propagated": 0, "total": total}
        self._log(f"Loaded {total} companies for industry classification")
        # {industry_categories} → generated closed category list
        # (single source of truth in shared/industry_taxonomy.py).
        guide = build_classification_guide()

        for idx, company in enumerate(companies, 1):
            if not self._running:
                self._log("Stopped by user.")
                break
            self._classify_industry(company, guide, stats, f"[{idx}/{total}]")
            self.progress.emit(idx, total)
            if idx % 50 == 0:
                self.stats_updated.emit(dict(stats))

        self._log(
            f"Done. classified={stats['classified']} fetch_failed={stats['fetch_failed']} "
            f"parse_failed={stats['parse_failed']} errors={stats['errors']} "
            f"propagated={stats['propagated']}"
        )
        self.finished_stats.emit(stats)

    def _classify_industry(self, company: dict, guide: str, stats: dict, step: str) -> None:
        """Fetch one homepage, ask the AI for its industry and store it.

        Args:
            company: The company row.
            guide: The category guide for the prompt.
            stats: The run's counters, updated in place.
            step: ``[n/total]`` for the log line.

        Raises:
            LLMError: No AI entry can answer now, or Stop (``no_answer_now``).
        """
        from bs4 import BeautifulSoup

        from shared.http_fetcher import fetch_raw_html
        from shared.industry_taxonomy import normalize_category

        name, website = company.get("name", ""), company.get("website", "")
        self._log(f"{step} {name} — {website}")
        raw_html = fetch_raw_html(website, timeout=15)
        if not raw_html:
            self._log("  → fetch failed")
            stats["fetch_failed"] += 1
            return
        soup = BeautifulSoup(raw_html, "html.parser")
        for tag in soup(["script", "style", "nav", "footer", "header"]):
            tag.decompose()
        website_text = " ".join(soup.get_text(separator=" ", strip=True).split())[:4000]
        data = self._industry_answer(name, website_text, guide, stats)
        if data is None:
            return
        # Safety net behind the enum constraint: a raw label was once written
        # unchecked, polluting the closed taxonomy with invented categories.
        category = normalize_category(str(data.get("category") or "").strip())
        subcategory = str(data.get("subcategory") or "").strip() if category else ""
        if not category:
            stats["parse_failed"] += 1
            self._log("  → no canonical category (Unbekannt or unmappable)")
            return
        if not self._config.dry_run:
            count = self._own_db.enrichment.update_industry_by_website(website, category, subcategory)
            if count > 1:
                stats["propagated"] += count - 1
                self._log(f"  → propagated to {count - 1} sibling(s) with same website")
        self._log(f"  → {category} / {subcategory}")
        stats["classified"] += 1

    def _industry_answer(self, name: str, website_text: str, guide: str,
                         stats: dict) -> dict | None:
        """Ask the AI for one firm's industry; the answer object, or None (counted).

        An answer that does not parse counts as ``parse_failed``; any other
        failure of this firm's request, or an answer that is not a JSON object,
        as one ``errors``.

        Raises:
            LLMError: No AI entry can answer now, or Stop (``no_answer_now``).
        """
        from shared.industry_taxonomy import industry_response_schema

        try:
            # Constrained decoding: the model cannot emit a category outside
            # the canonical taxonomy enum.
            # The guide is part of the prompt, not page text: never filtered.
            raw_text = self._ask(_INDUSTRY_PROMPT, {"website_text": website_text}, Policy.FULL,
                                 schema=industry_response_schema(),
                                 fixed={"industry_categories": guide}).strip()
            if "```json" in raw_text:
                raw_text = raw_text.split("```json")[1].split("```")[0].strip()
            elif "```" in raw_text:
                raw_text = raw_text.split("```")[1].split("```")[0].strip()
            data = json.loads(raw_text)
        except json.JSONDecodeError as exc:
            self._log(f"  → JSON parse error: {exc}")
            stats["parse_failed"] += 1
            return None
        except Exception as exc:
            if no_answer_now(exc):
                raise
            logger.error(f"Industry classify failed for {name}: {exc}")
            stats["errors"] += 1
            return None
        if not isinstance(data, dict):
            logger.error(f"Industry classify for {name}: answer is not an object: {raw_text[:80]}")
            stats["errors"] += 1
            return None
        return data

    # ------------------------------------------------------------------
    # The LLM client
    # ------------------------------------------------------------------

    @property
    def _llm(self) -> LLMClient:
        """The LLM client, for the AI modes (they check :meth:`_llm_ready` first).

        Raises:
            RuntimeError: The run has no LLM client.
        """
        llm = self._config.llm
        if llm is None:
            raise RuntimeError("EnrichmentWorker has no LLM client")
        return llm

    def _llm_ready(self) -> bool:
        """True when the LLM client has an entry; else end the run with an error."""
        llm = self._config.llm
        if llm is None or not llm.entries.entries:
            self._log(tr(K.common.ai_no_entries))
            self.finished_stats.emit({"error": tr(K.common.ai_no_entries)})
            return False
        return True

    def _prompt_exists(self, path: str) -> bool:
        """True when the bundled prompt file exists; else end the run with an error."""
        from shared.paths import get_resource_path

        if get_resource_path(path).is_file():
            return True
        self._log(f"[ERROR] Cannot read {path}")
        self.finished_stats.emit({"error": f"missing {path}"})
        return False

    def _ceo_client(self):
        """The CEO client on the LLM client, or None (run ended) without an entry."""
        if not self._llm_ready():
            return None
        from enrichment.ceo_gemini_client import CeoClient

        return CeoClient(self._config.llm, self._gate, self._on_llm_event)

    def _ask(self, path: str, values: dict[str, str], pii: Policy, schema: object = None,
             web_search: bool = False, fixed: dict[str, str] | None = None) -> str:
        """Send a prompt file with its values through the LLM client; the answer text.

        Args:
            path: The prompt file.
            values: Text for its slots.
            pii: What the privacy filter removes from *values*.
            schema: JSON schema of the answer, if any.
            web_search: Let the model search Google first (Gemini entries only).
            fixed: Slots that are part of the prompt, never filtered: never
                page text (see ``LLMClient.generate``).

        Raises:
            LLMError: See :mod:`shared.llm.retry`.
        """
        # Only a search run names the option: any Gemini option limits the call
        # to Gemini entries.
        options: dict[str, Any] = {"web_search": True} if web_search else {}
        return self._llm.generate(path, values, task="enrichment", pii=pii,
                                         fixed=fixed, schema=schema,
                                         gate=self._gate, on_event=self._on_llm_event,
                                         **options).text

    def _on_llm_event(self, event: LLMEvent) -> None:
        """Show the LLM client's failovers and waits in the log."""
        text = event_text(event)
        if text:
            self._log(text)

    def _log(self, message: str) -> None:
        """Emit a log line to the UI."""
        logger.info(message)
        self.log_line.emit(message)
