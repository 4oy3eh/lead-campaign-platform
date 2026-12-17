#!/usr/bin/env python3
"""The WZ pipeline: crawl a portion, send what is ready to Gemini, crawl on.

The full run crawls ~2.4M websites at ~2 sites a second, about two weeks.
Crawling all of it before classifying any of it would leave the Gemini
Batch API idle for those two weeks and show the first result at the end.
So the pipeline works in ticks. Each tick:

1. collects the run's finished batch jobs, verdicts and contacts alike
   (``batch_jobs.poll_jobs``);
2. writes contacts read since the last tick into ``companies``, empty
   fields only (``contacts.apply_run_contacts(pending_only=True)``);
3. submits the selection's classification queue, as far as the key's batch
   queue and the budget allow (``batch_jobs.submit_run``);
4. submits the contacts queue of what is classified
   (``contacts_batch.submit_contacts``);
5. crawls the next portion (:attr:`PipelineOptions.crawl_chunk` websites).
   Websites ``JunkWebsiteValidator`` flags (directories, chains, wikipedia)
   get ``junk_website`` and are not crawled.

When the selection is crawled, every website found dead until then is
crawled once more while Gemini works (a site that is down for a day is not
lost); then ticks only collect and submit until nothing is queued or in
flight. A restart retries the dead once more.

All state lives in the database (crawl cache, verdicts, batch jobs), so
stopping and starting again continues where it was. The run is published
at the start: verdicts become current as they are collected.

A new classifier (another judge profile, an update shipping a new prompt,
index or catalog) is a new run. In the app's mode
(:attr:`PipelineOptions.skip_classified`) that never costs a second payment:
the queue skips websites whose current verdict another run gave and those
an earlier run's judge job still owes; every run's open jobs are collected,
held against the budget and counted at their cost; contacts are read and
applied on the row of each website's current verdict, whichever run gave it.
"""
from __future__ import annotations

import json
import logging
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from database.wz import WzStore
from enrichment.wz_classifier.batch import (
    DEFAULT_CRAWL_WORKERS,
    DEFAULT_JOB_SIZE,
    DEFAULT_MAX_ENQUEUED_TOKENS,
    DEFAULT_POLL_INTERVAL,
    DEFAULT_PROFILE,
    DEFAULT_SEED,
    DEFAULT_TEMPERATURE,
    JUDGE_MODELS,
    JUDGE_PROFILES,
    MODEL_DEFAULT_TEMPERATURE,
    TIER_ENQUEUED_TOKENS,
    BudgetReached,
    GeminiEmbedder,
    enqueued_cap,
    JudgeSettings,
    Ledger,
    QuotaDayHalt,
    Resources,
    RetryPolicy,
    RunIdentity,
    crawl_stage,
    ensure_run,
    retry_busy,
)
from enrichment.wz_classifier.batch_jobs import (
    FINAL_STATES,
    NOT_QUEUED,
    SUBMIT_FAILED,
    BatchAccessError,
    PollSummary,
    RequestRenderer,
    SubmitSummary,
    _settle_ledger,
    poll_jobs,
    reserve_open_jobs,
    submit_run,
)
from enrichment.wz_classifier.contacts import apply_run_contacts
from enrichment.wz_classifier.contacts_batch import submit_contacts
from enrichment.wz_classifier.gemini_keys import entry_one
from enrichment.wz_classifier.selection import WZSelection
from enrichment.wz_classifier.service import (
    REASON_BUDGET_SPENT,
    REASON_CRAWL_INTERRUPTED,
    REASON_JOBS_HELD,
)

logger = logging.getLogger(__name__)

#: Websites crawled between two ticks: ~15 minutes at ~2 sites a second.
DEFAULT_CRAWL_CHUNK = 2_000
#: Queue websites handed to one submission; what does not fit waits.
DEFAULT_QUEUE_PAGE = 5_000
#: Waits after the crawl found the connection down: the first, doubling up
#: to the last, so a night without internet costs nothing but time.
NETWORK_PAUSE_FIRST = 60.0
NETWORK_PAUSE_MAX = 1_800.0
#: Waits while Google refuses jobs with nothing of ours in its queue: the
#: account's monthly spend cap (Tier 1 $250, Tier 2 $2,000) is the usual
#: cause, and it lifts with the month or a higher tier, not with a retry.
QUOTA_PAUSE_FIRST = 60.0
QUOTA_PAUSE_MAX = 3_600.0
#: How often an ``auto`` tier asks for the next tier's queue while websites
#: wait for room. A refusal costs nothing but one upload.
TIER_PROBE_INTERVAL = 6 * 3_600.0
#: The highest usage tier.
TOP_TIER = 3
#: Doublings after which a pause stops growing (its ceiling is reached long
#: before; this only keeps ``2 ** n`` finite in a run of weeks).
MAX_DOUBLINGS = 16
#: Asked when the crawl's circuit breaker trips: when any answers, the
#: internet works and the sites that failed together are dead, not the line.
NETWORK_PROBE_URLS = ("https://www.google.com", "https://www.cloudflare.com",
                      "https://www.wikipedia.org")


def internet_works(timeout: float = 5.0) -> bool:
    """Whether any of :data:`NETWORK_PROBE_URLS` answers at all.

    Args:
        timeout: Seconds per address.

    Returns:
        True on the first HTTP answer of any status.
    """
    import requests

    for url in NETWORK_PROBE_URLS:
        try:
            requests.head(url, timeout=timeout, allow_redirects=False)
            return True
        except requests.RequestException:
            continue
    return False

PHASES = ("crawl", "retry", "drain", "done")



@dataclass
class PipelineOptions:
    """What one pipeline works on and how.

    Attributes:
        selection: The websites.
        budget_usd: Cap on embedding plus every job's worst case, held
            until a job is collected and then counted at its actual cost.
        contacts: Read the Impressum contacts of classified websites.
        crawl_chunk: Websites crawled between two ticks.
        crawl_workers: Fetch threads.
        queue_page: Queue websites per submission.
        job_size: Lines per batch job.
        max_enqueued_tokens: One batch enqueued-token limit for every model,
            or None for no cap; ignored when *tier* is set.
        tier: The key's usage tier (1-3): each model's own limit at that
            tier (``batch.enqueued_cap``). None: *max_enqueued_tokens*.
        auto_tier: Start at *tier* and find the key's real tier: while
            websites wait for room, ask for the next tier's queue every
            *tier_probe_interval* seconds; Google either takes the job (the
            account was upgraded) or refuses it (back to the tier before).
        tier_probe_interval: Seconds between two such probes.
        poll_interval: Seconds between ticks once nothing is left to crawl.
        seed: Seed of the crawl order (the ``--sample`` hash order).
        results_dir: Where downloaded results are kept.
        skip_classified: The app's mode (see the module docstring): classify
            only websites no run has a current verdict or an open judge
            request for, and collect, pay and apply every run's open jobs.
            False (the command line's default): the run classifies its whole
            selection itself, as a research run must.
    """

    selection: WZSelection
    budget_usd: float | None = None
    contacts: bool = True
    crawl_chunk: int = DEFAULT_CRAWL_CHUNK
    crawl_workers: int = DEFAULT_CRAWL_WORKERS
    queue_page: int = DEFAULT_QUEUE_PAGE
    job_size: int = DEFAULT_JOB_SIZE
    max_enqueued_tokens: int | None = DEFAULT_MAX_ENQUEUED_TOKENS
    tier: int | None = None
    auto_tier: bool = False
    tier_probe_interval: float = TIER_PROBE_INTERVAL
    poll_interval: float = DEFAULT_POLL_INTERVAL
    seed: int = DEFAULT_SEED
    results_dir: str | Path | None = None
    skip_classified: bool = False


@dataclass
class PipelineSummary:
    """What the pipeline did so far; :meth:`snapshot` feeds the progress UI.

    Attributes:
        run_id: The run.
        phase: ``crawl``, ``retry``, ``drain`` or ``done``.
        ticks: Ticks made.
        crawled: Websites crawled (retries included).
        crawled_ok: Of those, classifiable documents.
        junk_sites: Websites ``JunkWebsiteValidator`` flagged before a crawl.
        retried: Dead websites crawled once more.
        judge_submitted: Websites sent to the judge.
        contacts_submitted: Websites sent to the contacts reader.
        coded / refused / errors: Verdicts collected.
        contacts_read / contacts_failed: Contacts reads collected.
        companies_updated: Company rows the contacts filled.
        spent_usd: Embedding plus collected jobs' actual cost.
        reserved_usd: Worst case of the jobs still at Google.
        tier: The usage tier whose queue limits apply, or None for one
            fixed limit.
        status: ``running`` or how it ended (a ``finish_wz_run`` status).
        reason: Why it stopped early, if it did.
        messages: Notes for the user.
    """

    run_id: int | None = None
    phase: str = "crawl"
    ticks: int = 0
    crawled: int = 0
    crawled_ok: int = 0
    junk_sites: int = 0
    retried: int = 0
    judge_submitted: int = 0
    contacts_submitted: int = 0
    coded: int = 0
    refused: int = 0
    errors: int = 0
    contacts_read: int = 0
    contacts_failed: int = 0
    companies_updated: int = 0
    spent_usd: float = 0.0
    reserved_usd: float = 0.0
    tier: int | None = None
    status: str = "running"
    reason: str = ""
    messages: list[str] = field(default_factory=list)

    def add_poll(self, poll: PollSummary) -> None:
        """Count what one poll collected."""
        self.coded += poll.coded
        self.refused += poll.refused
        self.errors += poll.errors
        self.contacts_read += poll.contacts_read
        self.contacts_failed += poll.contacts_failed

    def snapshot(self) -> dict:
        """The counters as a plain dict (no messages)."""
        data = {name: getattr(self, name) for name in self.__dataclass_fields__
                if name != "messages"}
        return data


class Pipeline:
    """Runs one :class:`PipelineOptions` to the end, or until stopped.

    Args:
        db: A connected manager with the WZ tables.
        settings: Judge settings, batch mode; they name the run.
        resources: Template and index.
        client: ``google.genai.Client``.
        options: What to work on.
        contacts_settings: ``ContactsSettings`` in batch mode (with
            ``options.contacts``).
        embedder: Embedder for retrieval; built on *client* when None.
        stop_event: Set to stop after the current step.
        progress: Called with :meth:`PipelineSummary.snapshot` after every
            step and with crawl progress dicts while crawling.
        policy: Backoff for transient API errors.
        host: This PC.
        crawl_fn: Crawler stand-in for tests.
        extract_config: ``ExtractConfig`` for the crawl.
        network_probe: Whether the internet works; :func:`internet_works`
            by default.
    """

    def __init__(self, db, settings: JudgeSettings, resources: Resources, client,
                 options: PipelineOptions, *, contacts_settings=None,
                 embedder=None, stop_event: threading.Event | None = None,
                 progress: Callable[[dict], None] | None = None,
                 policy: RetryPolicy | None = None, host: str = "",
                 crawl_fn: Callable | None = None, extract_config=None,
                 network_probe: Callable[[], bool] | None = None) -> None:
        if settings.mode != "batch":
            raise ValueError("the pipeline submits batch jobs: judge settings "
                             "need mode 'batch'")
        if options.contacts and (contacts_settings is None
                                 or contacts_settings.mode != "batch"):
            raise ValueError("contacts in the pipeline need batch-mode "
                             "ContactsSettings")
        self.db, self.settings, self.resources = db, settings, resources
        self.wz = WzStore(db)
        self.client, self.options = client, options
        self.contacts_settings = contacts_settings
        self.embedder = embedder or GeminiEmbedder(
            "", resources.embedding_config, client=entry_one(client))
        self.stop_event = stop_event or threading.Event()
        self.progress = progress
        self.policy, self.host = policy, host
        self.crawl_fn, self.extract_config = crawl_fn, extract_config
        self.network_probe = network_probe or internet_works
        self.summary = PipelineSummary()
        self.ledger = Ledger(options.budget_usd)
        self.own: dict[int, float] = {}
        self.quota_refusals = 0
        self.budget_refused = False
        self.retry_before = None
        self.network_pauses = 0
        self.quota_pauses = 0
        # Share of the documented queue limit asked for: halved by each
        # refusal, doubled back by each job Google takes, as the --until-done
        # rounds do, so jobs this database does not know about on the same
        # key do not get every submission refused.
        self.cap_scale = 1.0
        self.summary.tier = options.tier
        self.probe_from: int | None = None
        self.last_probe = time.monotonic()
        self._junk_validator = None
        # skip_classified: earlier runs whose jobs or contacts this pipeline
        # collects, pays and applies besides its own.
        self.other_runs: set[int] = set()

    # ------------------------------------------------------------------
    # The run
    # ------------------------------------------------------------------

    def run(self) -> PipelineSummary:
        """Work until done, stopped or halted; the run lock is held throughout.

        Returns:
            What happened.

        Raises:
            batch.RunBusy: Another session works on the same run.
        """
        from enrichment.wz_classifier.batch import (
            RunBusy,
            _busy_message,
            _unlock_quietly,
        )

        lock_key = RunIdentity.of(self.settings, self.resources).config_key()
        if not self.wz.try_lock_wz_run(lock_key):
            raise RunBusy(_busy_message(self.db, lock_key))
        renderer = RequestRenderer()
        try:
            self._start()
            self._loop(renderer)
        except BatchAccessError as exc:
            self._halt("failed", str(exc))
        finally:
            renderer.close()
            self._settle()
            self._finish()
            _unlock_quietly(self.db, lock_key)
        return self.summary

    def _start(self) -> None:
        """Create or resume the run, publish it and hold its open jobs."""
        identity = RunIdentity.of(self.settings, self.resources)
        note = json.dumps({
            "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "host": self.host, "stage": "pipeline",
            "selection": self.options.selection.note(),
            "budget_usd": self.options.budget_usd,
            "contacts": self.options.contacts}, ensure_ascii=False, sort_keys=True)
        run_id, created = ensure_run(self.db, identity, note, self.host)
        self.summary.run_id = run_id
        run = next(r for r in self.wz.list_wz_runs() if r["id"] == run_id)
        if not run.get("published"):
            retry_busy(self.wz.set_wz_run_published, run_id, True)
        # Jobs an earlier session left at Google are paid by this budget too:
        # held at their worst case until collected, like the pipeline's own.
        # In the app's mode that includes the jobs of earlier runs.
        self.own = reserve_open_jobs(self.db, self._jobs_run(), self.ledger)
        if self.options.skip_classified:
            self.other_runs = {job["run_id"] for job in self.wz.get_wz_batch_jobs(
                unresolved_only=True)} - {run_id}
        logger.info("%s run %d: %s; %s", "new" if created else "resuming",
                    run_id, self.settings.describe(),
                    self.options.selection.describe())

    def _loop(self, renderer: RequestRenderer) -> None:
        """Tick, then crawl a portion, retry dead sites or wait, until done."""
        while self.summary.status == "running":
            if self.stop_event.is_set():
                self._halt("stopped", "interrupted")
                break
            self._tick(renderer)
            if self.summary.status != "running":
                break
            if self.summary.phase == "crawl" and self._crawl_next():
                continue
            if self.summary.phase in ("crawl", "retry"):
                self.summary.phase = "retry"
                if self._retry_dead():
                    continue
                self.summary.phase = "drain"
            if self._drained():
                break
            if self.stop_event.wait(max(0.0, self.options.poll_interval)):
                self._halt("stopped", "interrupted")

    # ------------------------------------------------------------------
    # One tick
    # ------------------------------------------------------------------

    def _tick(self, renderer: RequestRenderer) -> None:
        """Collect, apply contacts, submit both queues; report."""
        self.summary.ticks += 1
        self.budget_refused = False
        run_id = self.summary.run_id
        polled = poll_jobs(self.db, self.client, run_id=self._jobs_run(),
                           results_dir=self.options.results_dir,
                           hold_runs={run_id})
        self.summary.add_poll(polled)
        for message in polled.messages:
            logger.info("poll: %s", message)
        _settle_ledger(self.db, self._jobs_run(), self.ledger, self.own)
        if self.options.contacts:
            for applied_run in sorted({run_id} | self.other_runs):
                applied = apply_run_contacts(self.db, applied_run, pending_only=True)
                self.summary.companies_updated += applied.companies_updated
        self._submit_judge(renderer)
        if self.options.contacts and self.summary.status == "running":
            self._submit_contacts()
        self._report()

    def _jobs_run(self) -> int | None:
        """The run whose jobs to collect and pay; None = every run (app mode)."""
        return None if self.options.skip_classified else self.summary.run_id

    def _submit_judge(self, renderer: RequestRenderer) -> None:
        """Hand the next page of the classification queue to ``submit_run``."""
        run_id = self.summary.run_id
        page = self.wz.get_wz_selection_queue(
            self.options.selection, run_id, self.options.queue_page,
            skip_classified=self.options.skip_classified)
        if not page:
            return
        current = submit_run(
            self.db, run_id, self.settings, self.resources, self.client,
            self.embedder, page, budget_usd=self.options.budget_usd,
            job_size=self.options.job_size,
            max_enqueued_tokens=self._cap(self.settings.model),
            stop_event=self.stop_event, policy=self.policy, host=self.host,
            renderer=renderer, ledger=self.ledger, finish=False)
        self.summary.judge_submitted += self._track(current)
        self._check_submission(current, "judge")
        self._probe_tier(current, self.settings.model)

    def _contacts_pages(self) -> dict[int, list[str]]:
        """The next page of the contacts queue, by the run each website is read on."""
        run_id = self.summary.run_id
        if not self.options.skip_classified:
            page = self.wz.get_wz_selection_contacts_queue(
                self.options.selection, run_id, self.options.queue_page)
            return {run_id: page} if page else {}
        pages: dict[int, list[str]] = {}
        for owner, website in self.wz.get_wz_current_contacts_queue(
                self.options.selection, self.options.queue_page):
            pages.setdefault(owner, []).append(website)
        self.other_runs |= set(pages) - {run_id}
        return pages

    def _submit_contacts(self) -> None:
        """Hand the next page of the contacts queue to ``submit_contacts``."""
        for owner, page in sorted(self._contacts_pages().items()):
            if self.summary.status != "running":
                return
            current = submit_contacts(
                self.db, owner, self.contacts_settings, self.client, page,
                budget_usd=self.options.budget_usd, job_size=self.options.job_size,
                max_enqueued_tokens=self._cap(self.contacts_settings.model),
                stop_event=self.stop_event, policy=self.policy, host=self.host,
                ledger=self.ledger)
            self.summary.contacts_submitted += self._track(current)
            self._check_submission(current, "contacts")
            self._probe_tier(current, self.contacts_settings.model)

    def _cap(self, model: str) -> int | None:
        """The batch queue limit a submission for *model* may fill."""
        if self.summary.tier is None:
            full = self.options.max_enqueued_tokens
        else:
            full = enqueued_cap(model, self.summary.tier)
        return None if full is None else max(1, int(full * self.cap_scale))

    def _track(self, current: SubmitSummary) -> int:
        """Hold this pipeline's new jobs in the ledger; websites submitted."""
        submitted = 0
        for job in current.jobs:
            if job.state not in NOT_QUEUED:
                self.own[job.job_id] = job.worst_case_usd
                submitted += job.websites
        return submitted

    def _check_submission(self, current: SubmitSummary, task: str) -> None:
        """Halt on a failed submission; remember budget and quota refusals."""
        if isinstance(current.halt, BudgetReached):
            self.budget_refused = True
            return
        if isinstance(current.halt, QuotaDayHalt):
            # Every Gemini entry is out until midnight Pacific time: nothing
            # can be sent before then, so the run ends with the daily-quota message.
            self._halt(current.halt.status, current.halt.reason)
            return
        if current.halt is not None and current.halt.status == "quota_exhausted":
            # The embedding calls ran out of quota: the same wall as a refused
            # job, waited out the same way rather than ending a run of weeks.
            self._quota_refused(task, current.halt.reason)
            return
        if current.halt is not None:
            self._halt(current.halt.status, current.halt.reason)
            return
        failed = next((job for job in current.jobs
                       if job.state == SUBMIT_FAILED), None)
        if failed is not None:
            self._halt("failed", f"{task} job {failed.display_name}: {failed.error}")
            return
        if current.refused:
            self.budget_refused = True
        if current.quota_refused:
            self._quota_refused(task, "queue full")
        elif any(job.state not in NOT_QUEUED for job in current.jobs):
            self.quota_refusals = self.quota_pauses = 0
            self.cap_scale = min(1.0, self.cap_scale * 2)

    def _quota_refused(self, task: str, why: str) -> None:
        """Count a refusal; a probe for a higher tier ends with it."""
        self.quota_refusals += 1
        if self.probe_from is not None:
            self.summary.tier, self.probe_from = self.probe_from, None
            why = (f"{why}: the key is not at a higher tier yet, back to Tier "
                   f"{self.summary.tier}")
        else:
            self.cap_scale /= 2
        self.summary.messages.append(
            f"tick {self.summary.ticks}: Google refused a {task} job ({why}); "
            f"it waits for the next tick")
        logger.warning(self.summary.messages[-1])

    def _probe_tier(self, current: SubmitSummary, model: str) -> None:
        """Confirm a probe Google took, or start one while websites wait."""
        if not self.options.auto_tier or self.summary.tier is None:
            return
        accepted = any(job.state not in NOT_QUEUED for job in current.jobs)
        if self.probe_from is not None:
            in_queue = current.enqueued_tokens + current.submitted_tokens
            if accepted and in_queue > enqueued_cap(model, self.probe_from):
                self.probe_from = None
                self._note(f"Google holds {in_queue:,} tokens of {model} in its "
                           f"batch queue: the key is at Tier {self.summary.tier}")
            return
        if (self.summary.tier >= TOP_TIER or not current.waiting
                or current.quota_refused or time.monotonic() - self.last_probe
                < self.options.tier_probe_interval):
            return
        self.probe_from, self.summary.tier = self.summary.tier, self.summary.tier + 1
        self.last_probe = time.monotonic()
        self._note(f"{current.waiting:,} websites wait for room at Tier "
                   f"{self.probe_from}: asking for Tier {self.summary.tier}'s queue")

    def _note(self, message: str) -> None:
        """A message for the user, logged."""
        self.summary.messages.append(f"tick {self.summary.ticks}: {message}")
        logger.info(self.summary.messages[-1])

    # ------------------------------------------------------------------
    # Crawling
    # ------------------------------------------------------------------

    def _crawl_next(self) -> bool:
        """Crawl the next portion; False when the selection is all crawled."""
        portion = self.wz.next_wz_uncrawled(self.options.selection,
                                            self.options.crawl_chunk,
                                            self.options.seed)
        if not portion:
            return False
        self._crawl(self._drop_junk_sites(portion), recrawl=False)
        return True

    def _retry_dead(self) -> bool:
        """Crawl dead websites once more; False when none is left to retry."""
        if self.retry_before is None:
            # Everything found dead up to the end of the first pass gets one
            # more try; a retry stamps a newer fetched_at and drops out.
            self.retry_before = self.wz.wz_clock()
        dead = self.wz.get_wz_dead_websites(self.options.selection,
                                            self.retry_before,
                                            self.options.crawl_chunk)
        if not dead:
            return False
        self.summary.retried += len(dead)
        self._crawl(dead, recrawl=True)
        return True

    def _drop_junk_sites(self, websites: list[str]) -> list[str]:
        """Flag directory, chain and platform websites; return the rest.

        ``JunkWebsiteValidator`` is the validator the AI Enricher tab runs;
        its flag (``junk_website``) takes the website out of every
        selection, so it is never crawled or classified.
        """
        if self._junk_validator is None:
            from validators.junk_website_validator import JunkWebsiteValidator
            self._junk_validator = JunkWebsiteValidator()
        keep = []
        for website in websites:
            if self._junk_validator.validate({"website": website}).valid:
                keep.append(website)
            else:
                retry_busy(self.db.enrichment.set_junk_website_by_website, website)
                self.summary.junk_sites += 1
        return keep

    def _crawl(self, websites: list[str], *, recrawl: bool) -> None:
        """Crawl *websites* and count; a stopped crawl stops the pipeline.

        When the circuit breaker trips, the internet is asked directly: if it
        works, the sites that failed together are dead and are crawled again
        with the breaker off, so they are recorded (and get the one retry
        after the pass); if it does not, the pipeline waits and crawls on.
        """
        if not websites:
            return
        crawled = self._crawl_once(websites, recrawl=recrawl, breaker=None)
        if crawled.network_down and not self.stop_event.is_set():
            if self.network_probe():
                logger.warning("tick %d: %s, but the internet works: recording "
                               "them as dead", self.summary.ticks, crawled.reason)
                crawled = self._crawl_once(websites, recrawl=False, breaker=False)
            else:
                self._wait_for_network(crawled.reason)
                return
        if crawled.stopped:
            self._halt("stopped", f"crawl: {crawled.reason}" if crawled.reason
                       else REASON_CRAWL_INTERRUPTED)
        else:
            self.network_pauses = 0

    def _crawl_once(self, websites: list[str], *, recrawl: bool,
                    breaker: bool | None):
        """One ``crawl_stage`` call, counted into the summary."""
        crawled = crawl_stage(
            self.db, websites, workers=self.options.crawl_workers,
            extract_config=self.extract_config, crawl_fn=self.crawl_fn,
            stop_event=self.stop_event, progress=self.progress,
            recrawl=recrawl, breaker=breaker)
        self.summary.crawled += crawled.crawled
        self.summary.crawled_ok += crawled.statuses.get("ok", 0)
        return crawled

    def _wait_for_network(self, reason: str) -> None:
        """Pause after the connection looked down; the next tick crawls on.

        The sites that failed were not recorded as dead, so nothing is lost.
        A run of weeks must not end on one night without internet: the wait
        doubles from :data:`NETWORK_PAUSE_FIRST` to :data:`NETWORK_PAUSE_MAX`
        and resets once a portion comes through.
        """
        delay = min(NETWORK_PAUSE_MAX, NETWORK_PAUSE_FIRST
                    * 2 ** min(self.network_pauses, MAX_DOUBLINGS))
        self.network_pauses += 1
        message = (f"tick {self.summary.ticks}: {reason}; crawling again in "
                   f"{delay / 60:.0f} min")
        self.summary.messages.append(message)
        logger.warning(message)
        if self.stop_event.wait(delay):
            self._halt("stopped", "interrupted")

    # ------------------------------------------------------------------
    # The end
    # ------------------------------------------------------------------

    def _drained(self) -> bool:
        """Whether nothing is queued or in flight; halts when nothing can move."""
        run_id = self.summary.run_id
        open_jobs = self.wz.get_wz_batch_jobs(run_id=self._jobs_run(), unresolved_only=True)
        if any(job["state"] not in FINAL_STATES for job in open_jobs):
            return False
        if open_jobs:
            self._halt("stopped", REASON_JOBS_HELD.format(n=len(open_jobs)))
            return True
        queued = bool(self.wz.get_wz_selection_queue(
            self.options.selection, run_id, 1,
            skip_classified=self.options.skip_classified))
        if self.options.contacts and not queued:
            queued = bool(self.wz.get_wz_current_contacts_queue(self.options.selection, 1)
                          if self.options.skip_classified
                          else self.wz.get_wz_selection_contacts_queue(
                              self.options.selection, run_id, 1))
        if not queued:
            self.summary.phase, self.summary.status = "done", "completed"
            return True
        if self.budget_refused:
            self._halt("stopped", REASON_BUDGET_SPENT)
            return True
        if self.quota_refusals:
            self._wait_for_quota()
        return False

    def _wait_for_quota(self) -> None:
        """Wait while Google refuses with nothing of ours in its queue.

        Not a full queue then, but the account: its monthly spend cap (Tier 1
        $250, Tier 2 $2,000) or a quota of the moment. Both lift on their
        own (the new month, an automatic tier upgrade), so the pipeline waits
        and tries again instead of ending, from :data:`QUOTA_PAUSE_FIRST`
        doubling to :data:`QUOTA_PAUSE_MAX`.
        """
        delay = min(QUOTA_PAUSE_MAX, QUOTA_PAUSE_FIRST
                    * 2 ** min(self.quota_pauses, MAX_DOUBLINGS))
        self.quota_pauses += 1
        self._note(f"Google refuses jobs with nothing of this run in its queue: "
                   f"the key's monthly spend cap (Tier 1 $250, Tier 2 $2,000) "
                   f"is probably reached; trying again in {delay / 60:.0f} min")
        if self.stop_event.wait(delay):
            self._halt("stopped", "interrupted")

    def _halt(self, status: str, reason: str) -> None:
        """Stop the loop with *status*; the first reason is kept."""
        if self.summary.status == "running":
            self.summary.status, self.summary.reason = status, reason
            logger.warning("pipeline stops (%s): %s", status, reason)

    def _settle(self) -> None:
        """Count collected jobs at their actual cost; record the money.

        A probe Google neither confirmed nor refused leaves the tier it
        started from as the one reported.
        """
        if self.probe_from is not None:
            self.summary.tier, self.probe_from = self.probe_from, None
        run_id = self.summary.run_id
        if run_id is None:
            return
        try:
            _settle_ledger(self.db, self._jobs_run(), self.ledger, self.own)
        except Exception as exc:  # noqa: BLE001 - never mask the real outcome
            logger.warning("could not settle the budget ledger: %s", exc)
        self.summary.spent_usd = self.ledger.spent_usd
        self.summary.reserved_usd = self.ledger.reserved_usd

    def _finish(self) -> None:
        """Finish the run unless its judge jobs are still at Google."""
        run_id = self.summary.run_id
        if run_id is None or self.summary.status == "running":
            return
        try:
            if self.wz.get_wz_batch_jobs(run_id=run_id, unresolved_only=True,
                                         task="judge"):
                return
            retry_busy(self.wz.finish_wz_run, run_id,
                       self.summary.status)
        except Exception as exc:  # noqa: BLE001 - never mask the real outcome
            logger.error("could not finish run %d: %s", run_id, exc)

    def _report(self) -> None:
        """Log the tick and hand the counters to the progress callback."""
        self.summary.spent_usd = self.ledger.spent_usd
        self.summary.reserved_usd = self.ledger.reserved_usd
        s = self.summary
        logger.info("tick %d (%s): crawled %d (ok %d, junk sites %d), sent "
                    "%d to the judge, %d to contacts; collected coded %d, "
                    "refused %d, errors %d, contacts %d; $%.2f spent, $%.2f "
                    "reserved", s.ticks, s.phase, s.crawled, s.crawled_ok,
                    s.junk_sites, s.judge_submitted, s.contacts_submitted,
                    s.coded, s.refused, s.errors, s.contacts_read,
                    s.spent_usd, s.reserved_usd)
        if self.progress is not None:
            self.progress({"pipeline": s.snapshot()})


def run_pipeline(db, settings: JudgeSettings, resources: Resources, client,
                 options: PipelineOptions, **kwargs) -> PipelineSummary:
    """Build a :class:`Pipeline` and run it.

    Args:
        db: A connected manager with the WZ tables.
        settings: Judge settings, batch mode.
        resources: Template and index.
        client: ``google.genai.Client``.
        options: What to work on.
        **kwargs: Keyword arguments of :class:`Pipeline`.

    Returns:
        What happened.
    """
    return Pipeline(db, settings, resources, client, options, **kwargs).run()


def format_pipeline(summary: PipelineSummary) -> str:
    """The pipeline's result for the command line and the app's log."""
    s = summary
    lines = [
        f"pipeline  run {s.run_id}: {s.status} after {s.ticks} tick(s), phase "
        f"{s.phase}" + (f" ({s.reason})" if s.reason else ""),
        f"crawl     {s.crawled:,} crawled ({s.crawled_ok:,} classifiable), "
        f"{s.retried:,} dead retried, {s.junk_sites:,} junk websites flagged",
        f"gemini    {s.judge_submitted:,} sent to the judge, "
        f"{s.contacts_submitted:,} to contacts; collected coded {s.coded:,}, "
        f"refused {s.refused:,}, errors {s.errors:,}, contacts "
        f"{s.contacts_read:,} (failed {s.contacts_failed:,})",
        f"companies {s.companies_updated:,} rows filled from contacts",
        f"cost      ${s.spent_usd:.2f} spent, ${s.reserved_usd:.2f} still "
        f"reserved for jobs at Google",
    ]
    lines.extend(f"note      {message}" for message in s.messages[-5:])
    return "\n".join(lines)




# =========================================================================
# The app's settings
# =========================================================================

def app_judge_settings(config, profile: str | None = None) -> JudgeSettings:
    """The judge the app's pipeline runs, batch mode.

    Gemini 3 models take a thinking level and their own temperature, 2.5
    models thinking budget 0 and temperature 0, as the command line does.
    ``wz.judge_profile`` picks the prompt: ``standard`` runs on
    ``wz.judge_model``, any other profile on the model it was measured with.

    Args:
        config: ``ConfigManager``, or the service's ``ReadOnlyConfig``.
        profile: Judge profile to use instead of ``wz.judge_profile`` (the
            one a running request was started with).

    Returns:
        Checked judge settings.

    Raises:
        ValueError: The configured profile or model is unknown or the
            settings are invalid.
    """
    wz = config.settings.wz
    profile = profile or wz.judge_profile
    if profile not in JUDGE_PROFILES:
        raise ValueError(f"wz.judge_profile {profile!r} is not one of "
                         f"{sorted(JUDGE_PROFILES)}")
    model = (wz.judge_model if profile == DEFAULT_PROFILE
             else JUDGE_PROFILES[profile].model)
    spec = JUDGE_MODELS.get(model)
    if spec is None:
        raise ValueError(f"wz.judge_model {model!r} is not one of "
                         f"{sorted(JUDGE_MODELS)}")
    thinking = ({"thinking_budget": 0} if spec.thinking_budget
                else {"thinking_level": wz.thinking_level})
    settings = JudgeSettings(
        model=model, temperature=(DEFAULT_TEMPERATURE if spec.sampling
                                  else MODEL_DEFAULT_TEMPERATURE),
        max_output_tokens=wz.max_output_tokens,
        top_k=wz.top_k, mode="batch", profile=profile,
        **thinking)
    for warning in settings.check():
        logger.warning(warning)
    return settings


def app_run_key(config, profile: str | None = None) -> str:
    """The run identity the app's analysis would work on now.

    Reads the prompt, catalog and index (~0.2 s), as the service does when it
    starts, so the app can tell the user before a Start whether the
    classifier differs from the last run's.

    Args:
        config: ``ConfigManager``, or the service's ``ReadOnlyConfig``.
        profile: Judge profile; ``wz.judge_profile`` when None.

    Returns:
        ``RunIdentity.config_key()``.
    """
    from enrichment.wz_classifier.batch import load_resources

    settings = app_judge_settings(config, profile=profile)
    return RunIdentity.of(settings, load_resources(profile=settings.profile)).config_key()


def app_contacts_settings(config):
    """The contacts reader of the app's pipeline, batch mode.

    Args:
        config: ``ConfigManager``, or the service's ``ReadOnlyConfig``.

    Returns:
        ``ContactsSettings``.
    """
    from enrichment.wz_classifier.contacts_stage import (
        ContactsSettings,
        load_contacts_template,
    )

    return ContactsSettings.build(config.settings.wz.contacts_model,
                                  "batch", load_contacts_template())


def app_pipeline_options(config, selection: WZSelection,
                         budget_usd: float) -> PipelineOptions:
    """The pipeline options the app runs with.

    Args:
        config: ``ConfigManager``, or the service's ``ReadOnlyConfig``.
        selection: From the tab's shared filter.
        budget_usd: From the tab's budget field.

    Returns:
        The options; the batch queue limits follow ``wz.batch_tier``: a fixed
        tier, or ``auto`` (start at Tier 1 and find the key's real tier).
        ``skip_classified`` is on: a changed classifier never pays twice.

    Raises:
        ValueError: ``wz.batch_tier`` is not ``auto``, 1, 2 or 3.
    """
    wz = config.settings.wz
    auto = str(wz.batch_tier).strip().lower() == "auto"
    tier = 1 if auto else int(wz.batch_tier)
    if tier not in TIER_ENQUEUED_TOKENS:
        raise ValueError(f"wz.batch_tier {wz.batch_tier!r} is not 'auto', 1, 2 or 3")
    return PipelineOptions(
        selection=selection, budget_usd=float(budget_usd), skip_classified=True,
        contacts=wz.contacts,
        crawl_chunk=wz.crawl_chunk,
        crawl_workers=wz.crawl_workers,
        tier=tier, auto_tier=auto)
