#!/usr/bin/env python3
"""Judge through the Gemini Batch API: submit, poll, collect, cancel.

The Batch API runs the same ``generateContent`` requests asynchronously, at
half the list price, with a 24-hour turnaround target; Google expires a job
that has not finished after 48 hours. ``run --mode batch`` prepares documents
exactly as interactive mode does (:class:`batch.DocumentSource`: the same
queue, verdict reuse, retrieval and prompt) and, instead of calling the
model, writes one JSONL line per distinct document::

    {"key": "<sha1(website)[:16]>", "request": {<generateContent body>}}

uploads it with the Files API and creates the job with
``client.batches.create(model=..., src="files/...")`` (google-genai 1.59;
https://ai.google.dev/gemini-api/docs/batch-mode, read 2026-10-03).

**The request is the interactive request.** A line's ``request`` is the
exact JSON body the SDK sends for ``client.models.generate_content`` with the
same prompt and :meth:`batch.JudgeSettings.generate_config`.
:class:`RequestRenderer` captures it by pointing an SDK client at an
in-process httpx transport that records the request instead of sending it,
so the SDK's own serialisation (schema transformation,
``property_ordering``, ``thinkingConfig``) is reused rather than rewritten.
Google: "You can include any request configurations you would use in a
standard non-batch request"; per-request ``generationConfig`` with a response
schema and ``thinkingConfig.thinkingBudget = 0`` is honoured (Google
developer forum, confirmed by users of 2.5 Flash batch). The poll checks the
second claim on every response: one that spent thinking tokens although the
budget is 0 is counted and reported.

**Nothing is lost across a restart.** Before anything is uploaded,
``wz_batch_jobs`` and ``wz_batch_requests`` record the job and which website
each key belongs to. The job's display name is unique and goes to Google as
well, so a job whose creation was cut off (crash between ``create`` and
recording its name) is found again by name, and one that never reached
Google is released back to the queue after :data:`ORPHAN_AFTER`.

**Polling is idempotent.** Results are matched by key, in whatever order
they come, and stored through ``store_wz_batch_results``, which claims each
request, stores its verdict and counts its tokens in one transaction. A
second poll, or a poll after a crash half way through, stores and counts
only what is still open.

**Failures go back to the queue.** A line with an error, a line missing from
the results, and every open request of a job that failed or expired get an
error result (attempts + 1), so a later ``run`` resubmits them, up to
``WZ_MAX_ATTEMPTS``. A cancelled job releases its requests without counting
an attempt.

**Budget.** A whole job is in flight from the moment it is created, so its
worst case (every line's input bound and its output ceiling, at batch price)
must fit in what is left of ``--budget-usd``. A job that does not fit is not
submitted, and neither is any job after it.

**The key's batch queue is capped.** Google limits the tokens a key may
have enqueued in batch jobs at once (gemini-2.5-flash: 3,000,000 at Tier 1,
see :data:`batch.TIER_ENQUEUED_TOKENS`); a job over it is refused with 429
RESOURCE_EXHAUSTED. Every line's input is estimated at
:data:`batch.ENQUEUE_BYTES_PER_TOKEN` bytes per token (an overestimate), each
job records its estimate, and a submission fills at most
:data:`batch.ENQUEUED_HEADROOM` of ``--max-enqueued-tokens`` together with
the jobs of the same model still pending or running. What does not fit
waits in the queue: nothing is recorded for it and no attempt is spent. A
429 without quota details on creation is the same condition: the job's
websites are released unattempted and the run stays ``running``.

**One key per job.** The create goes through the LLM client's retry engine
over the Gemini entries of the AI list (:class:`GeminiKeys`): a minute limit
waits the server's ``retryDelay`` or the next entry takes over, a daily
quota takes the entry out (every entry out: :class:`batch.QuotaDayHalt`).
Each job records the fingerprint of its key (``key_fp``) before
the create and is polled, recovered and cancelled with that key.
``run --until-done``
(:func:`submit_until_done`) polls and submits round after round until the
run's queue is empty, under one budget for all rounds.
"""
from __future__ import annotations

import contextlib
import copy
import hashlib
import json
import logging
import os
import secrets
import tempfile
import threading
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

from database.wz import WzStore
from enrichment.wz_classifier.batch import (
    DEFAULT_JOB_SIZE,
    DEFAULT_MAX_ENQUEUED_TOKENS,
    DEFAULT_POLL_INTERVAL,
    ENQUEUED_HEADROOM,
    FATAL,
    PILOT_OUTPUT_TOKENS,
    QUEUE_CHUNK,
    RATE_LIMITED,
    STORE_BATCH,
    TIER_ENQUEUED_TOKENS,
    WORST_PROMPT_BYTES,
    DocumentSource,
    Halt,
    JudgeSettings,
    Ledger,
    PreparedDoc,
    Resources,
    RetryPolicy,
    Usage,
    _title,
    chunked,
    classify_error,
    copy_verdict,
    enqueue_tokens,
    error_result,
    finish_reason_of,
    llm_halt,
    read_reply,
    refused_by_server,
    retry_busy,
)
from enrichment.wz_classifier.gemini_keys import GeminiKeys, as_keys, fingerprint, own_keys
from enrichment.wz_classifier.index import Candidate
from shared.llm.errors import ErrorKind, LLMError
from shared.llm.failover import ListEntry
from shared.llm.gemini import classify_gemini

logger = logging.getLogger(__name__)

#: MIME type for the JSONL upload, as in Google's batch-mode examples.
UPLOAD_MIME_TYPE = "jsonl"
#: Remote states whose results file is read.
RESULT_STATES = frozenset({"JOB_STATE_SUCCEEDED", "JOB_STATE_PARTIALLY_SUCCEEDED"})
#: Remote states whose open requests go back to the queue as errors.
REQUEUE_STATES = frozenset({"JOB_STATE_FAILED", "JOB_STATE_EXPIRED"})
#: Remote states whose open requests are released without an attempt.
RELEASE_STATES = frozenset({"JOB_STATE_CANCELLED"})
#: Every final remote state.
FINAL_STATES = RESULT_STATES | REQUEUE_STATES | RELEASE_STATES
#: Local states of a job that does not exist at Google (yet).
PREPARING = "preparing"
UPLOADED = "uploaded"
ABANDONED = "abandoned"
SUBMIT_FAILED = "submit_failed"
#: Google answered the upload or the creation with 429 RESOURCE_EXHAUSTED:
#: the key's batch queue is full. Released unattempted, resolved at once.
QUOTA_REFUSED = "quota_refused"
#: Local states of a job that never got into Google's queue (an abandoned
#: one was released by another process before it was created, or cancelled
#: right after).
NOT_QUEUED = frozenset({SUBMIT_FAILED, QUOTA_REFUSED, ABANDONED})
#: Tokens counted per line of a job recorded before ``estimated_tokens``
#: existed: the largest prompt the estimate expects.
LEGACY_TOKENS_PER_LINE = enqueue_tokens(WORST_PROMPT_BYTES)
#: ``--until-done``: quota refusals in a row, with nothing of this database
#: in the key's queue, before it gives up (``quota_exhausted``).
MAX_QUOTA_REFUSALS = 5
#: ``--until-done``: longest wait after a quota refusal, in seconds.
MAX_QUOTA_BACKOFF = 1_800.0
#: A local job without a remote name older than this is recovered: found at
#: Google by its display name, or released back to the queue.
ORPHAN_AFTER = timedelta(hours=1)
#: German judge prompts run at about 3.5 characters per token (the pilot's
#: ~17k-character prompts came to ~4.8k tokens); used for the expected cost
#: recorded on a job, never for the budget.
CHARS_PER_TOKEN = 3.5
#: Remote jobs scanned when looking for a lost job by display name.
MAX_LISTED_JOBS = 2_000
#: A job whose results have more unreadable (or, when it succeeded,
#: missing) lines than this share is held instead of settled: nothing is
#: stored and nothing goes back to the queue until someone looks. One bad
#: line is noise; one in ten is a format change or a bug, and settling it
#: would turn paid answers into errors that the next run pays for again.
MAX_UNREADABLE_SHARE = 0.10
#: ... and at least this many lines: in a small final round one or two bad
#: lines already pass the share, which held the job for nothing.
MIN_HELD_LINES = 5
#: A website whose batch line failed with a 5xx goes back unattempted; the
#: time it fails like that for the MAX_SERVER_RELEASES-th time it becomes an
#: error result instead (an attempt spent), so a document the backend always
#: fails on cannot come back forever.
MAX_SERVER_RELEASES = 3
#: ``run --until-done`` stops when this many rounds in a row stored nothing
#: but 5xx releases: Google's batch backend is failing, and going on would
#: only spend the documents' attempts.
MAX_SERVER_ROUNDS = 2
#: Folder under the app data dir that keeps downloaded results.
RESULTS_DIR_NAME = "wz_batch_results"


class BatchAccessError(RuntimeError):
    """The API refused the key (401, 403, a revoked or blocked key).

    Every later call fails the same way, so a poll that kept treating it
    as a passing hiccup would poll forever.
    """


def _raise_if_refused(exc: BaseException, what: str) -> None:
    """Raise :class:`BatchAccessError` when *exc* says the key is refused.

    Args:
        exc: What an API call raised.
        what: The call, for the message.

    Raises:
        BatchAccessError: *exc* is a 401, 403, 404 or a refused key.
    """
    if classify_error(exc) == FATAL:
        raise BatchAccessError(f"{what}: the API refused the request "
                               f"({type(exc).__name__}: {exc}); check the key "
                               f"and its project") from exc


def state_name(state) -> str:
    """``JOB_STATE_*`` name of a job state given as enum or string."""
    name = getattr(state, "name", None) or str(state or "")
    return name.split(".")[-1]


def request_key(website: str, used: set[str]) -> str:
    """The JSONL key of a website's line: ``sha1(website)[:16]``.

    Short and stable, unlike the raw URL. Should two websites ever share the
    16-character prefix within one job, the full 40-character digest is used.

    Args:
        website: The line's (primary) website.
        used: Keys taken in this job already.

    Returns:
        A key not in *used*.

    Raises:
        ValueError: Two websites share the full digest.
    """
    digest = hashlib.sha1(website.encode("utf-8")).hexdigest()
    for length in (16, 40):
        if digest[:length] not in used:
            return digest[:length]
    raise ValueError(f"two websites share sha1 {digest}")


class RequestRenderer:
    """Serialises a judge request exactly as the SDK sends it interactively.

    The SDK client sends to an in-process ``httpx.MockTransport`` that
    records the JSON body and answers with an empty response; nothing leaves
    the machine, and the placeholder API key goes nowhere.
    """

    def __init__(self) -> None:
        """Build the recording client."""
        import httpx
        from google import genai
        from google.genai import types

        self._body: dict | None = None
        self._http = httpx.Client(transport=httpx.MockTransport(self._capture))
        self._client = genai.Client(
            api_key="render-only-never-sent",
            http_options=types.HttpOptions(httpx_client=self._http))

    def _capture(self, request):
        """Record a request body instead of sending it."""
        import httpx

        self._body = json.loads(request.content)
        return httpx.Response(200, json={"candidates": []})

    def render(self, settings: JudgeSettings, doc: PreparedDoc) -> dict:
        """The ``generateContent`` body of one judge request.

        Args:
            settings: Model and generation settings.
            doc: The prepared document.

        Returns:
            The JSON body as a dict.

        Raises:
            RuntimeError: The SDK sent nothing.
        """
        self._body = None
        self._client.models.generate_content(
            model=settings.model, contents=doc.prompt,
            config=settings.config_for(doc))
        if self._body is None:
            raise RuntimeError("the SDK produced no request to render")
        return self._body

    def close(self) -> None:
        """Close the recording transport."""
        self._http.close()


def batch_line(key: str, request: dict) -> str:
    """One JSONL line of a batch input file."""
    return json.dumps({"key": key, "request": request}, ensure_ascii=False,
                      separators=(",", ":"))


@dataclass
class PlannedLine:
    """One JSONL line: a distinct document and every website serving it.

    Attributes:
        key: The line's key.
        primary: The website whose request is sent and billed.
        duplicates: Websites with the identical document.
        worst_case_usd: Input bound and output ceiling at batch price.
        expected_usd: Typical cost, for the job record.
        tokens: Input tokens it puts in the key's batch queue (estimate).
    """

    key: str
    primary: PreparedDoc
    duplicates: list[PreparedDoc] = field(default_factory=list)
    worst_case_usd: float = 0.0
    expected_usd: float = 0.0
    tokens: int = 0

    @property
    def websites(self) -> int:
        """Websites the line answers for."""
        return 1 + len(self.duplicates)


@dataclass
class SubmittedJob:
    """One job ``run --mode batch`` created or tried to.

    Attributes:
        job_id: Local id.
        display_name: Unique name, sent to Google too.
        job_name: ``batches/...`` once created.
        lines: JSONL lines.
        websites: Websites covered.
        worst_case_usd: Reserved against the budget.
        expected_usd: Typical cost.
        state: Local or remote state.
        error: Why submission failed, if it did.
        tokens: Input tokens it puts in the key's batch queue (estimate).
        halt: The stage ends with it: Stop, every Gemini entry out, ten
            minutes of limits (see ``batch.llm_halt``).
    """

    job_id: int
    display_name: str
    job_name: str | None
    lines: int
    websites: int
    worst_case_usd: float
    expected_usd: float
    state: str
    error: str = ""
    tokens: int = 0
    halt: Halt | None = None


@dataclass
class SubmitSummary:
    """What ``run --mode batch`` did.

    Attributes:
        run_id: The run.
        jobs: Jobs created.
        refused: ``(lines, websites, worst case)`` per job left unsubmitted
            because its worst case did not fit the budget.
        lines: JSONL lines planned.
        websites: Websites in those lines.
        reused: Verdicts copied for identical documents, no request needed.
        answered: Contacts answered without a request (no Impressum).
        failed: Error results stored without a request (unreadable
            document, embedding failure).
        deferred: Websites whose document is in flight in an earlier job.
        waiting: Websites left in the queue unattempted because the key's
            batch queue had no room (the token cap, or a 429 on creation),
            or because a submission failed or was stopped before them.
        waiting_lines: Of those, lines prepared but not submitted.
        quota_refused: Google refused a job with 429 RESOURCE_EXHAUSTED.
        enqueued_tokens: Tokens of jobs of the model pending or running at
            Google before this submission (estimates).
        cap_tokens: Tokens the key's batch queue may hold by the cap, or
            None without a cap.
        submitted_tokens: Tokens of the jobs this submission created.
        open_reserved_usd: Worst case of the run's jobs still open from
            earlier invocations, held against this budget first.
        embed_usd: Embedding cost of this invocation.
        halt: Why preparing stopped early, if it did.
        status: The run status this invocation recorded, or ``running``
            while jobs are pending or websites wait for room.
    """

    run_id: int
    jobs: list[SubmittedJob] = field(default_factory=list)
    refused: list[tuple[int, int, float]] = field(default_factory=list)
    lines: int = 0
    websites: int = 0
    reused: int = 0
    failed: int = 0
    deferred: int = 0
    waiting: int = 0
    waiting_lines: int = 0
    quota_refused: bool = False
    answered: int = 0
    enqueued_tokens: int = 0
    cap_tokens: int | None = None
    submitted_tokens: int = 0
    open_reserved_usd: float = 0.0
    embed_usd: float = 0.0
    halt: Halt | None = None
    status: str = "running"

    @property
    def ok(self) -> bool:
        """Everything submitted: nothing refused, halted, waiting or failed."""
        return (not self.refused and self.halt is None and not self.waiting
                and not any(job.error for job in self.jobs))

    @property
    def refused_websites(self) -> int:
        """Websites of the jobs the budget refused."""
        return sum(websites for _, websites, _ in self.refused)


def expected_line_usd(settings: JudgeSettings, doc: PreparedDoc) -> float:
    """Typical cost of one line, for the job record (never for the budget)."""
    price = settings.price
    tokens = len(doc.prompt) / CHARS_PER_TOKEN
    return (tokens * price.input + PILOT_OUTPUT_TOKENS * price.output) / 1_000_000


def _store_plan_results(db, run_id: int, results: list[dict], usage: Usage) -> None:
    """Store results that need no request, with their usage."""
    wz = WzStore(db)
    for batch in chunked(results, STORE_BATCH):
        retry_busy(wz.store_wz_results, run_id, batch)
    delta = usage.delta()
    if delta:
        retry_busy(wz.add_wz_run_usage, run_id, delta)


def job_tokens(job: dict) -> int:
    """Tokens a recorded job holds in the key's batch queue (estimate).

    A job recorded before ``estimated_tokens`` existed counts every line at
    the largest prompt the estimate expects.
    """
    tokens = job.get("estimated_tokens")
    if tokens is not None:
        return int(tokens)
    return int(job.get("request_count") or 0) * LEGACY_TOKENS_PER_LINE


def in_flight_jobs(db, model: str) -> list[dict]:
    """This database's jobs of *model* that may sit in the key's batch queue.

    Every unresolved job whose last known state is not final: pending or
    running at Google, or being submitted (``preparing``, ``uploaded``),
    which may be at Google already. A finished job no longer counts, even
    before its results are collected.

    Args:
        db: The manager.
        model: The model; the limit applies per model, and a job counts
            for the model it runs (its own, whatever the run judges with).

    Returns:
        Job rows.
    """
    wz = WzStore(db)
    return [job for job in wz.get_wz_batch_jobs(unresolved_only=True)
            if job["model"] == model and job["state"] not in FINAL_STATES]


def enqueued_tokens(db, model: str) -> int:
    """Estimated tokens of :func:`in_flight_jobs`."""
    return sum(job_tokens(job) for job in in_flight_jobs(db, model))


def quota_message(model: str, exc: BaseException) -> str:
    """What a 429 on upload or creation means, for the job record and log."""
    tiers = ", ".join(f"Tier {tier} {tokens:,}"
                      for tier, tokens in TIER_ENQUEUED_TOKENS.items())
    return (f"429 RESOURCE_EXHAUSTED ({type(exc).__name__}: {str(exc)[:120]}): "
            f"the key's batch enqueued-token limit for {model} ({tiers} tokens) "
            f"is full, counting jobs this database does not know about, or the "
            f"key has 100 batch jobs at once. The websites are back in the queue "
            f"unattempted; 'run ... --until-done' submits them as running jobs "
            f"finish, or lower --max-enqueued-tokens")


def submission_note(summary: SubmitSummary, host: str | None) -> str:
    """One JSON line for the run's notes: what a submission left behind.

    ``batch poll`` reads the latest one when it collects a run's last job:
    the run is ``completed`` only when that submission left nothing behind.
    """
    note = {
        "event": "submit",
        "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "host": host,
        "jobs": [job.job_id for job in summary.jobs
                 if job.state not in NOT_QUEUED],
        "websites": sum(job.websites for job in summary.jobs
                        if job.state not in NOT_QUEUED),
        "waiting": summary.waiting,
        "refused": summary.refused_websites,
        "deferred": summary.deferred,
        "quota": summary.quota_refused,
        "failed": any(job.state == SUBMIT_FAILED for job in summary.jobs),
        "halt": summary.halt.status if summary.halt is not None else None,
    }
    return json.dumps(note, ensure_ascii=False, sort_keys=True)


def last_submission(notes: str | None) -> dict:
    """The latest :func:`submission_note` in a run's notes, or ``{}``."""
    for line in reversed((notes or "").splitlines()):
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if isinstance(entry, dict) and entry.get("event") == "submit":
            return entry
    return {}


def unfinished_status(halt: str | None, failed: bool, refused: int,
                      waiting: int) -> str | None:
    """How a run with nothing left in flight ends, given what was left behind.

    Args:
        halt: Status of a halt (interrupted, budget, quota, broken key).
        failed: A submission failed.
        refused: Websites the budget refused.
        waiting: Websites waiting for room in the key's batch queue, or for
            an identical document in flight.

    Returns:
        The status to record, or None: the run stays ``running`` because
        its websites only wait for room.
    """
    if halt:
        return halt
    if failed:
        return "failed"
    if refused:
        return "stopped"
    if waiting:
        return None
    return "completed"


def reserve_open_jobs(db, run_id: int | None, ledger: Ledger) -> dict[int, float]:
    """Hold the worst case of the run's jobs still open against the budget.

    ``--budget-usd`` is per invocation, but a job an earlier invocation
    submitted (and a crash or Ctrl+C left behind) is still to be paid: it
    counts at its worst case until it is collected, then at its actual cost.
    Without this, the same command after a crash started from zero and spent
    its whole budget again on top of the jobs still running.

    Args:
        db: The manager.
        run_id: The run, or None for the open jobs of every run (the app's
            pipeline, which collects and pays earlier runs' jobs too).
        ledger: This invocation's ledger.

    Returns:
        ``{job id: worst case reserved}``, for settling them later.
    """
    wz = WzStore(db)
    reserved = {job["id"]: float(job["worst_case_usd"])
                for job in wz.get_wz_batch_jobs(run_id=run_id, unresolved_only=True)}
    for worst in reserved.values():
        ledger.reserve(worst)
    if reserved:
        logger.info("budget: $%.2f held for %d job(s) still open from earlier "
                    "invocations", sum(reserved.values()), len(reserved))
    return reserved


def submit_run(db, run_id: int, settings: JudgeSettings, resources: Resources,
               client, embedder, websites: Sequence[str], *,
               budget_usd: float | None, job_size: int = DEFAULT_JOB_SIZE,
               max_enqueued_tokens: int | None = DEFAULT_MAX_ENQUEUED_TOKENS,
               stop_event: threading.Event | None = None,
               policy: RetryPolicy | None = None, host: str | None = None,
               renderer: RequestRenderer | None = None,
               ledger: Ledger | None = None, finish: bool = True) -> SubmitSummary:
    """Prepare a run's queue and submit what fits as Gemini batch jobs.

    What fits: the key's batch queue holds at most
    :data:`batch.ENQUEUED_HEADROOM` of *max_enqueued_tokens*, counting the
    jobs of the same model still pending or running (:func:`in_flight_jobs`,
    whose states are refreshed first). When nothing is in flight, at least
    one line goes, so a run never stalls on a single large prompt. Preparing
    stops once the prepared lines fill the room, so a 10,000-site queue is
    not read in full for every round. The rest stays in the queue,
    unattempted, and is counted as waiting.

    Args:
        db: A connected manager with the WZ tables.
        run_id: The run (``execution_mode = batch``).
        settings: Judge settings, ``mode='batch'``.
        resources: Template and index.
        client: ``google.genai.Client`` (``models``, ``files``, ``batches``).
        embedder: Embedder for retrieval misses (interactive, it is cheap).
        websites: The sample.
        budget_usd: Cap: embedding spent plus every job's worst case.
        job_size: Lines per job.
        max_enqueued_tokens: The key's batch enqueued-token limit for the
            model, or None for no cap.
        stop_event: Set to stop before the next job.
        policy: Backoff for rate-limited embedding calls.
        host: This PC, recorded on each job.
        renderer: Request renderer; built when omitted.
        ledger: Budget ledger shared by several rounds; a new one over
            *budget_usd* when omitted.
        finish: Record the run's status when nothing of it is in flight.
            ``--until-done`` passes False and finishes the run itself.

    Returns:
        What was submitted. The run is finished here when no job is pending
        and no website waits for room; otherwise ``batch poll`` or a later
        round finishes it.
    """
    wz = WzStore(db)
    stop_event = stop_event or threading.Event()
    summary = SubmitSummary(run_id=run_id)
    if ledger is None:
        ledger = Ledger(budget_usd)
        open_jobs = reserve_open_jobs(db, run_id, ledger)
        summary.open_reserved_usd = sum(open_jobs.values())
    room = None
    if max_enqueued_tokens is not None:
        refresh_states(db, client, in_flight_jobs(db, settings.model))
        summary.enqueued_tokens = enqueued_tokens(db, settings.model)
        summary.cap_tokens = int(max_enqueued_tokens * ENQUEUED_HEADROOM)
        room = summary.cap_tokens - summary.enqueued_tokens
    open_sites = wz.get_wz_open_batch_websites(run_id)
    open_hashes = {content_hash for content_hash in open_sites.values() if content_hash}
    source = DocumentSource(db, run_id, settings, resources, embedder, ledger,
                            policy, stop_event, keys=own_keys(client))
    lines: dict[str, PlannedLine] = {}
    used_keys: set[str] = set()
    planned_tokens = 0
    queue = [w for w in websites if w not in open_sites]
    unprepared: list[str] = []
    # Every prompt holds the template, so no line fits in less room than it.
    smallest_line = enqueue_tokens(len(resources.template.encode("utf-8")))
    full = (room is not None and summary.enqueued_tokens > 0
            and room < smallest_line)
    if full:
        unprepared = queue
        logger.info("the key's batch queue is full (%s of %s tokens in jobs of %s): "
                    "nothing is prepared", f"{summary.enqueued_tokens:,}",
                    f"{summary.cap_tokens:,}", settings.model)
    for position, chunk in enumerate([] if full else chunked(queue, QUEUE_CHUNK)):
        if stop_event.is_set():
            summary.halt = Halt("stopped", "interrupted")
            unprepared = queue[position * QUEUE_CHUNK:]
            break
        if room is not None and lines and planned_tokens >= room:
            unprepared = queue[position * QUEUE_CHUNK:]
            break
        if position:
            logger.info("prepared %d of %d websites: %d lines so far",
                        position * QUEUE_CHUNK, len(queue), len(lines))
        plan = source.prepare(chunk)
        usage = Usage(embed_chars=plan.embed_chars, cost_usd=plan.embed_usd)
        for result in plan.reused:
            usage.count(result["outcome"], reused=True)
        for result in plan.failed:
            usage.count("error")
        _store_plan_results(db, run_id, plan.reused + plan.failed, usage)
        summary.reused += len(plan.reused)
        summary.failed += len(plan.failed)
        summary.embed_usd += plan.embed_usd
        for doc in plan.docs:
            if doc.content_hash and doc.content_hash in open_hashes:
                summary.deferred += 1
                continue
            dedupe = doc.content_hash or f"site:{doc.website}"
            # Only the prompt is sent; the text and a duplicate's prompt would
            # just hold memory, tens of KB per document on a 10k queue.
            doc.text = ""
            if dedupe in lines:
                doc.prompt = ""
                lines[dedupe].duplicates.append(doc)
                continue
            key = request_key(doc.website, used_keys)
            used_keys.add(key)
            tokens = enqueue_tokens(len(doc.prompt.encode("utf-8")))
            planned_tokens += tokens
            lines[dedupe] = PlannedLine(
                key=key, primary=doc,
                worst_case_usd=settings.worst_case_usd(doc.input_tokens_max),
                expected_usd=expected_line_usd(settings, doc), tokens=tokens)
        if plan.halt:
            summary.halt = plan.halt
            unprepared = queue[(position + 1) * QUEUE_CHUNK:]
            break
    planned = list(lines.values())
    summary.lines = len(planned)
    summary.websites = sum(line.websites for line in planned)
    taken = _fit(planned, room, nothing_in_flight=summary.enqueued_tokens == 0)
    waiting = planned[len(taken):]
    interrupted = summary.halt is not None and summary.halt.reason == "interrupted"
    own_renderer = renderer is None
    renderer = renderer or (RequestRenderer() if taken and not interrupted else None)
    groups = list(chunked(taken, max(1, job_size)))
    try:
        submitted_groups = _submit_groups(
            db, client, run_id, settings, groups, renderer, ledger, summary,
            budget_usd=budget_usd, host=host, policy=policy,
            stop_event=stop_event, interrupted=interrupted)
    finally:
        if own_renderer and renderer is not None:
            renderer.close()
    for group in groups[submitted_groups:]:
        waiting.extend(group)
    summary.waiting_lines = len(waiting)
    summary.waiting = sum(line.websites for line in waiting)
    if unprepared:
        summary.waiting += len(retry_busy(wz.get_wz_queue_websites,
                                          unprepared, run_id))
    retry_busy(wz.append_wz_run_notes, run_id, submission_note(summary, host))
    if finish and not wz.get_wz_batch_jobs(run_id=run_id, unresolved_only=True,
                                           task="judge"):
        status = unfinished_status(
            summary.halt.status if summary.halt is not None else None,
            any(job.state == SUBMIT_FAILED for job in summary.jobs),
            summary.refused_websites, summary.waiting)
        if status is not None:
            summary.status = status
            retry_busy(wz.finish_wz_run, run_id, status)
    return summary


def _submit_groups(db, client, run_id: int, settings, groups: list[list[PlannedLine]],
                   renderer, ledger: Ledger, summary: SubmitSummary, *,
                   budget_usd: float | None, host: str | None,
                   policy: RetryPolicy | None, stop_event: threading.Event,
                   interrupted: bool = False, task: str = "judge",
                   prompt_sha256: str | None = None) -> int:
    """Submit planned groups as jobs while the budget and Google allow.

    Shared by WZ and contacts submissions: each group is one job, reserved
    at its worst case first; a job over the budget, a 429, a failed or
    released submission ends the loop.

    Returns:
        How many groups were dealt with (submitted or refused by the
        budget); the rest wait for a later round.
    """
    submitted_groups = 0
    for position, group in enumerate(groups):
        if interrupted or stop_event.is_set():
            summary.halt = summary.halt or Halt("stopped", "interrupted")
            break
        worst = sum(line.worst_case_usd for line in group)
        if not ledger.affordable(worst):
            summary.refused = [
                (len(rest), sum(line.websites for line in rest),
                 sum(line.worst_case_usd for line in rest))
                for rest in groups[position:]]
            logger.warning(
                "batch job of %d lines not submitted: its worst case $%.2f "
                "does not fit the budget ($%.2f left of $%.2f)", len(group),
                worst, (budget_usd or 0) - ledger.committed(), budget_usd or 0)
            return len(groups)
        ledger.reserve(worst)
        job = _submit_job(db, client, run_id, settings, group, renderer, worst,
                          host, policy, stop_event, task=task,
                          prompt_sha256=prompt_sha256)
        summary.jobs.append(job)
        if job.halt is not None:
            summary.halt = summary.halt or job.halt
        submitted_groups = position + 1
        if job.state in NOT_QUEUED:
            ledger.release(worst)
        if job.state == QUOTA_REFUSED:
            summary.quota_refused = True
            submitted_groups = position
            logger.warning("job %d: %s", job.job_id, job.error)
        elif job.state == ABANDONED:
            # Released by another process mid-submission: its websites
            # are back in the queue, unattempted.
            submitted_groups = position
        elif job.state not in NOT_QUEUED:
            summary.submitted_tokens += job.tokens
        if job.error:
            break
    return submitted_groups


def _fit(planned: list[PlannedLine], room: int | None, *,
         nothing_in_flight: bool) -> list[PlannedLine]:
    """The leading lines that fit the room in the key's batch queue.

    Args:
        planned: Lines in queue order.
        room: Tokens free under the cap, or None for no cap.
        nothing_in_flight: Nothing of the model is in the key's queue; then
            the first line goes even when it alone exceeds the room.

    Returns:
        A prefix of *planned*.
    """
    if room is None:
        return list(planned)
    taken: list[PlannedLine] = []
    used = 0
    for line in planned:
        if used + line.tokens > room and (taken or not nothing_in_flight):
            break
        taken.append(line)
        used += line.tokens
    return taken


def _request_rows(group: list[PlannedLine]) -> list[dict]:
    """``create_wz_batch_job`` rows: one per website of the job's lines."""
    rows = []
    for line in group:
        members = [(line.primary, True)] + [(d, False) for d in line.duplicates]
        for doc, primary in members:
            rows.append({
                "website": doc.website, "request_key": line.key,
                "is_primary": primary, "content_hash": doc.content_hash,
                "language": doc.language, "score_margin": doc.score_margin,
                "candidates": [(c.code, c.score) for c in doc.candidates],
            })
    return rows


class _UploadFailed(Exception):
    """The input file could not be uploaded (it retries itself; the engine must not)."""


class _CreateUnknown(Exception):
    """``batches.create`` got a 5xx or no answer: the job may exist at Google."""


class _QueueFull(Exception):
    """A 429 without quota details on ``batches.create``: the key's batch queue is full."""


class _Released(Exception):
    """Another process released the job while it was being submitted."""


class _JobCreation:
    """Upload and create one job on a Gemini entry; one attempt per entry.

    The job row exists before anything is sent. Before each ``create`` the
    row records the input file and ``key_fp`` of the entry, so a crash
    between the create and recording its name leaves a job the poll finds by
    display name with that key. A create is sent once per entry and never
    again after an unknown outcome (5xx, no answer).
    """

    def __init__(self, db, keys: GeminiKeys, job: SubmittedJob, settings: JudgeSettings,
                 path: str, policy: RetryPolicy, stop_event: threading.Event) -> None:
        """Bind the job and its input file."""
        self.db, self.keys, self.job, self.settings = db, keys, job, settings
        self.path, self.policy, self.stop_event = path, policy, stop_event
        self.uploads: dict[str, tuple[object, str]] = {}
        self.used: tuple[object, str] | None = None

    def create(self, entry: ListEntry):
        """Upload (once per entry) and create the job with *entry*'s key."""
        client, fp = self.keys.client(entry), fingerprint(entry)
        if fp not in self.uploads:
            try:
                uploaded = _upload(client, self.path, self.job.display_name,
                                   self.policy, self.stop_event)
            except Exception as exc:
                raise _UploadFailed(str(exc)) from exc
            self.uploads[fp] = (client, uploaded.name)
        file_name = self.uploads[fp][1]
        if not retry_busy(WzStore(self.db).update_wz_batch_job, self.job.job_id,
                          {"input_file": file_name, "state": UPLOADED, "key_fp": fp},
                          only_unresolved=True):
            raise _Released()
        self.job.state, self.used = UPLOADED, self.uploads[fp]
        try:
            return client.batches.create(model=self.settings.model, src=file_name,
                                         config={"display_name": self.job.display_name})
        except Exception as exc:
            if not refused_by_server(exc):
                raise _CreateUnknown(f"{type(exc).__name__}: {exc}") from exc
            error = classify_gemini(exc)
            if error is not None and error.kind is ErrorKind.RATE_UNKNOWN:
                raise _QueueFull(str(exc)) from exc
            raise

    def delete_uploads(self, keep: tuple[object, str] | None = None) -> None:
        """Delete the input files no job will read (all but *keep*)."""
        for client, name in self.uploads.values():
            if (client, name) != keep:
                _delete_upload(client, name)


def _submit_job(db, client, run_id: int, settings: JudgeSettings,
                group: list[PlannedLine], renderer: RequestRenderer,
                worst: float, host: str | None, policy: RetryPolicy | None = None,
                stop_event: threading.Event | None = None, task: str = "judge",
                prompt_sha256: str | None = None) -> SubmittedJob:
    """Record, upload and create one job on the first usable Gemini entry.

    The order makes every crash recoverable: rows first (nothing sent yet),
    then the upload (a file at Google is harmless, so a failed one is
    retried, see :func:`_upload`), then the job, whose unique display name
    and recorded key let the poll find it even if its name was never
    recorded here. The create goes through the LLM client's retry engine
    (:meth:`GeminiKeys.run`): a minute limit waits the server's
    ``retryDelay`` or the next entry takes over (with its own upload); a
    daily quota takes the entry out until midnight Pacific time.
    """
    wz = WzStore(db)
    marker = "c" if task == "contacts" else ""
    display_name = f"wz-r{run_id}-{marker}{secrets.token_hex(4)}"
    rows = _request_rows(group)
    expected = sum(line.expected_usd for line in group)
    tokens = sum(line.tokens for line in group)
    job_id = retry_busy(wz.create_wz_batch_job, run_id, display_name, rows,
                        task=task, model=settings.model,
                        prompt_sha256=prompt_sha256,
                        worst_case_usd=worst, estimated_usd=expected,
                        estimated_tokens=tokens, host=host)
    job = SubmittedJob(job_id=job_id, display_name=display_name, job_name=None,
                       lines=len(group), websites=len(rows), worst_case_usd=worst,
                       expected_usd=expected, state=PREPARING, tokens=tokens)
    keys = as_keys(client)
    stop_event = stop_event or threading.Event()
    path = _write_input(group, settings, renderer)
    creation = _JobCreation(db, keys, job, settings, path, policy or RetryPolicy(),
                            stop_event)
    try:
        created = keys.run(creation.create, stop_event)
    except Exception as exc:  # noqa: BLE001 - sorted in _not_created
        return _not_created(db, job, run_id, settings, task, creation, exc)
    finally:
        with contextlib.suppress(OSError):
            os.unlink(path)
    creation.delete_uploads(keep=creation.used)
    return _record_created(db, creation.used[0], job, created, tokens, worst)


def _write_input(group: list[PlannedLine], settings: JudgeSettings,
                 renderer: RequestRenderer) -> str:
    """Write the job's JSONL input to a temporary file; its path."""
    handle = tempfile.NamedTemporaryFile(
        "w", encoding="utf-8", suffix=".jsonl", prefix="wz_batch_", delete=False)
    with handle:
        for line in group:
            handle.write(batch_line(line.key, renderer.render(settings, line.primary)))
            handle.write("\n")
    return handle.name


def _not_created(db, job: SubmittedJob, run_id: int, settings: JudgeSettings, task: str,
                 creation: _JobCreation, exc: Exception) -> SubmittedJob:
    """Record why no job was created; release its websites unless it may exist."""
    cause = exc.__cause__ if isinstance(exc, (_UploadFailed, _QueueFull)) else exc
    if isinstance(exc, _CreateUnknown):
        # A transport failure or a 5xx: the job may exist at Google. The
        # poll looks for it by display name, with its key, before giving up
        # on it, so nothing is released (and paid twice) on a guess.
        job.error = f"job creation failed: {exc}"
        retry_busy(WzStore(db).update_wz_batch_job, job.job_id, {"error": job.error})
        creation.delete_uploads(keep=creation.used)
        return job
    creation.delete_uploads()
    if isinstance(exc, _Released):
        # Another process released the job meanwhile ('batch abandon', or a
        # poll that took it for an orphan); its websites may be submitted
        # again elsewhere, so nothing may be created for it any more.
        job.state = ABANDONED
        job.error = ("released by another process while it was being uploaded; "
                     "nothing was created")
        logger.warning("job %d: %s", job.job_id, job.error)
        return job
    job.state, job.error = _refusal(exc, cause, settings, task, job)
    release_job(db, job.job_id, run_id, job.state, job.error)
    return job


def _refusal(exc: Exception, cause: BaseException | None, settings: JudgeSettings,
             task: str, job: SubmittedJob) -> tuple[str, str]:
    """The local state and error of a job Google did not create."""
    if isinstance(exc, _QueueFull) or (isinstance(exc, _UploadFailed)
                                       and classify_error(cause) == RATE_LIMITED):
        # The key's batch queue is full: a quota answer, not a failure.
        return QUOTA_REFUSED, quota_message(settings.model, cause)
    if isinstance(exc, _UploadFailed):
        return SUBMIT_FAILED, f"upload failed: {type(cause).__name__}: {cause}"
    if not isinstance(exc, LLMError):
        raise exc
    job.halt = llm_halt(exc, f"{task} job")
    error = f"job creation failed: {exc.db_message}"
    if job.halt is not None and job.halt.status == "quota_exhausted":
        return QUOTA_REFUSED, job.halt.reason
    if job.halt is not None and job.halt.status == "stopped":
        return ABANDONED, f"stopped before it was created ({exc.db_message})"
    return SUBMIT_FAILED, error


def _record_created(db, client, job: SubmittedJob, created, tokens: int,
                    worst: float) -> SubmittedJob:
    """Record the created job's name; cancel it when it was released meanwhile."""
    wz = WzStore(db)
    job.job_name = created.name
    job.state = state_name(created.state) or "JOB_STATE_PENDING"
    if not retry_busy(wz.update_wz_batch_job, job.job_id,
                      {"job_name": created.name, "state": job.state},
                      stamp=("submitted_at",), only_unresolved=True):
        # Released by another process while the creation was under way: the
        # websites are back in the queue, so this job must not run as well.
        job.error = ("released by another process while it was being created; "
                     "cancelled at once")
        try:
            client.batches.cancel(name=created.name)
        except Exception as exc:  # noqa: BLE001 - recorded, and visible below
            job.error = (f"released by another process while it was being "
                         f"created; cancelling it failed ({type(exc).__name__}: "
                         f"{exc}): cancel {created.name} by hand")
        retry_busy(wz.update_wz_batch_job, job.job_id,
                   {"job_name": created.name, "state": "JOB_STATE_CANCELLING",
                    "error": job.error[:500]})
        job.state = ABANDONED
        logger.error("job %d: %s", job.job_id, job.error)
        return job
    logger.info("submitted %s: %d lines for %d websites, ~%s tokens, worst case "
                "$%.2f", created.name, job.lines, job.websites, f"{tokens:,}", worst)
    return job


def _upload(client, path: str, display_name: str, policy: RetryPolicy,
            stop_event: threading.Event):
    """Upload a job's input file, retrying a transient failure.

    No job exists yet, so a retry can cost nothing twice: at worst an extra
    copy of the file sits at Google until it expires. A 429 (the key's queue
    is full), a 4xx and a refused key are not retried.

    Args:
        client: ``google.genai.Client``.
        path: The JSONL file.
        display_name: The job's display name.
        policy: Backoff between tries.
        stop_event: Cuts a backoff short.

    Returns:
        The uploaded file.

    Raises:
        Exception: What the last try raised.
    """
    retries = 0
    while True:
        try:
            return client.files.upload(
                file=path,
                config={"display_name": display_name, "mime_type": UPLOAD_MIME_TYPE})
        except Exception as exc:
            if (classify_error(exc) in (RATE_LIMITED, FATAL) or refused_by_server(exc)
                    or retries >= policy.retries):
                raise
            delay = policy.delay(retries)
            retries += 1
            logger.warning("upload of %s failed (%s: %s), retry %d/%d in %.1fs",
                           display_name, type(exc).__name__, exc, retries,
                           policy.retries, delay)
            if stop_event.wait(delay):
                raise


def _delete_upload(client, name: str) -> None:
    """Delete an input file no job will read; Google would expire it in 48 h.

    Best effort: the Files API keeps at most 20 GB per project, and a
    refused job should not hold any of it.
    """
    try:
        client.files.delete(name=name)
    except Exception as exc:  # noqa: BLE001 - it expires anyway
        logger.info("could not delete %s (%s); it expires in 48 h", name, exc)


def release_job(db, job_id: int, run_id: int, state: str, error: str = "") -> int:
    """Send a job's open requests back to the queue without a result.

    Args:
        db: The manager.
        job_id: The job.
        run_id: Its run.
        state: Local state to record.
        error: Why.

    Returns:
        Requests released.
    """
    wz = WzStore(db)
    open_requests = wz.get_wz_batch_requests(job_id, unresolved_only=True)
    items = [{"website": row["website"], "outcome": "released", "result": None}
             for row in open_requests]
    released = 0
    for batch in chunked(items, STORE_BATCH):
        released += len(retry_busy(wz.store_wz_batch_results, job_id, run_id,
                                   batch))
    fields = {"state": state}
    if error:
        fields["error"] = error[:500]
    retry_busy(wz.update_wz_batch_job, job_id, fields)
    retry_busy(wz.resolve_wz_batch_job, job_id)
    return released


# =========================================================================
# Poll
# =========================================================================

@dataclass
class PollSummary:
    """What one poll did.

    Attributes:
        jobs: Open jobs looked at.
        pending: Of those, still running at Google (or not downloadable yet).
        resolved: Jobs fully settled by this poll.
        held: Jobs left unsettled because too many result lines could not
            be read (see :data:`MAX_UNREADABLE_SHARE`).
        coded: Verdicts stored, coded.
        refused: Verdicts stored, refused.
        errors: Error results stored (failed lines, missing lines, expired
            jobs).
        reused: Verdicts copied to websites with the identical document.
        released: Requests sent back to the queue without a result.
        server_released: Of those, the ones whose line failed with a 5xx.
        contacts_read: Contacts reads stored (contacts jobs).
        contacts_failed: Failed contacts reads stored (contacts jobs).
        cost_usd: Batch price of the responses this poll stored.
        thinking_responses: Responses this poll stored that spent thinking
            tokens although the run's thinking budget is 0.
        finished_runs: ``(run_id, status)`` of runs this poll finished.
        messages: Notes for the user.
    """

    jobs: int = 0
    pending: int = 0
    resolved: int = 0
    held: int = 0
    coded: int = 0
    refused: int = 0
    errors: int = 0
    reused: int = 0
    released: int = 0
    server_released: int = 0
    contacts_read: int = 0
    contacts_failed: int = 0
    cost_usd: float = 0.0
    thinking_responses: int = 0
    finished_runs: list[tuple[int, str]] = field(default_factory=list)
    messages: list[str] = field(default_factory=list)


def default_results_dir() -> Path:
    """Where downloaded results are kept: ``<app data dir>/wz_batch_results``."""
    from shared.paths import get_app_data_dir

    return Path(get_app_data_dir()) / RESULTS_DIR_NAME


def save_results(job: dict, payload: bytes, results_dir: Path) -> tuple[str, str]:
    """Keep a downloaded results file before anything parses it.

    A parser bug, a crash or a format change then costs a re-parse
    (``batch recollect``), never a second payment.

    Args:
        job: The job row (its unique display name names the file).
        payload: The downloaded bytes.
        results_dir: Directory to keep it in.

    Returns:
        ``(path, sha256)``.
    """
    results_dir = Path(results_dir)
    results_dir.mkdir(parents=True, exist_ok=True)
    path = results_dir / f"{job['display_name']}.jsonl"
    digest = hashlib.sha256(payload).hexdigest()
    # A name of its own: two polls of the same job (two PCs, or a poll next
    # to --until-done) no longer write one shared ".part" file.
    handle, partial = tempfile.mkstemp(dir=results_dir, prefix=f"{path.name}.",
                                       suffix=".part")
    try:
        with os.fdopen(handle, "wb") as out:
            out.write(payload)
        os.replace(partial, path)
    except OSError:
        # Windows refuses the replace while the other poll has the file
        # open; the file it wrote is the same download, so that is enough.
        with contextlib.suppress(OSError):
            os.unlink(partial)
        if not (path.exists()
                and hashlib.sha256(path.read_bytes()).hexdigest() == digest):
            raise
    return str(path), digest


def load_saved_results(job: dict) -> bytes | None:
    """The results file saved for a job, when it is there and intact."""
    path = job.get("results_path")
    if not path or not os.path.exists(path):
        return None
    with open(path, "rb") as handle:
        data = handle.read()
    expected = job.get("results_sha256")
    if expected and hashlib.sha256(data).hexdigest() != expected:
        logger.warning("saved results %s do not match their sha256; "
                       "downloading again", path)
        return None
    return data


def _fetch_results(db, client, job: dict, result_file: str, results_dir: Path,
                   summary: PollSummary) -> bytes | None:
    """The job's results: the saved copy, else downloaded and saved first."""
    wz = WzStore(db)
    payload = load_saved_results(job)
    if payload is not None:
        return payload
    try:
        payload = client.files.download(file=result_file)
    except Exception as exc:  # noqa: BLE001 - retried by the next poll
        _raise_if_refused(exc, f"downloading the results of job {job['id']}")
        summary.pending += 1
        summary.messages.append(f"job {job['id']}: could not download "
                                f"{result_file} ({type(exc).__name__}: {exc}); "
                                f"next poll")
        return None
    if isinstance(payload, str):
        payload = payload.encode("utf-8")
    path, digest = save_results(job, payload, results_dir)
    retry_busy(wz.update_wz_batch_job, job["id"],
               {"results_path": path, "results_sha256": digest})
    job["results_path"], job["results_sha256"] = path, digest
    return payload


#: A job whose key is not among the Gemini entries of the AI list.
#: The WZ service reads the settings once, at its start (``ReadOnlyConfig``), so a
#: key added back is seen only after the analysis is started again.
_KEY_MISSING = ("job {job}: the Gemini key that created it is not in the AI list (any "
                "more); add it again under Settings > AI and restart the WZ analysis "
                "(it reads the AI list only when it starts) to collect it")
#: Answers that mean "this key's project does not have the job".
_NOT_THIS_PROJECT = frozenset({ErrorKind.AUTH, ErrorKind.MODEL})


def _get_remote(db, keys: GeminiKeys, job: dict):
    """``batches.get`` of a job with the key that created it.

    A job recorded before ``key_fp`` is asked with each Gemini entry in
    list order; a 401/403/404 means another project, and the entry that has
    the job is recorded. Any other failure (a 429, a 5xx) is raised: it
    proves nothing about the job, and the next poll asks again.

    Returns:
        ``(client, remote job)``, or None when no entry of the list has it.

    Raises:
        Exception: What ``batches.get`` raised.
    """
    candidates = keys.clients_for(job.get("key_fp"))
    for position, (fp, client) in enumerate(candidates):
        try:
            remote = client.batches.get(name=job["job_name"])
        except Exception as exc:
            error = classify_gemini(exc)
            if (not job.get("key_fp") and position < len(candidates) - 1
                    and error is not None and error.kind in _NOT_THIS_PROJECT):
                continue
            raise
        if not job.get("key_fp"):
            retry_busy(WzStore(db).update_wz_batch_job, job["id"], {"key_fp": fp})
            job["key_fp"] = fp
        return client, remote
    return None


def poll_jobs(db, client, *, run_id: int | None = None,
              now: datetime | None = None,
              results_dir: str | Path | None = None,
              hold_runs: frozenset[int] | set[int] = frozenset()) -> PollSummary:
    """Refresh every open job and settle the finished ones.

    Args:
        db: A connected manager.
        client: The Gemini entries (:class:`GeminiKeys`), or one client.
            Each job is read with the key that created it (``key_fp``); a
            job recorded before that with each entry in list order.
        run_id: Only this run's jobs.
        now: Current time, for recovering orphaned jobs.
        results_dir: Where downloaded results are kept; defaults to
            :func:`default_results_dir`.
        hold_runs: Runs whose status this poll leaves alone even when their
            last job settles: ``--until-done`` finishes its run itself.

    Returns:
        What happened.

    Raises:
        BatchAccessError: The API refused the key; no later poll can work.
    """
    wz = WzStore(db)
    keys = as_keys(client)
    summary = PollSummary()
    now = now or datetime.now(timezone.utc)
    results_dir = Path(results_dir) if results_dir else default_results_dir()
    runs = {run["id"]: run for run in wz.list_wz_runs()}
    settled: dict[int, list[str]] = {}
    for job in wz.get_wz_batch_jobs(run_id=run_id, unresolved_only=True):
        summary.jobs += 1
        if not job["job_name"]:
            _recover(db, keys, job, now, summary,
                     runs[job["run_id"]].get("config_key"))
            continue
        try:
            found = _get_remote(db, keys, job)
        except Exception as exc:  # noqa: BLE001 - one job's hiccup, not the poll's
            _raise_if_refused(exc, f"reading the state of job {job['id']}")
            summary.pending += 1
            summary.messages.append(f"job {job['id']}: could not read its state "
                                    f"({type(exc).__name__}: {exc}); next poll")
            continue
        if found is None:
            summary.pending += 1
            summary.messages.append(_KEY_MISSING.format(job=job["id"]))
            continue
        job_client, remote = found
        state = state_name(remote.state)
        dest = getattr(remote, "dest", None)
        result_file = getattr(dest, "file_name", None) if dest is not None else None
        fields = {"state": state}
        if result_file:
            fields["result_file"] = result_file
        remote_error = getattr(remote, "error", None)
        if remote_error:
            fields["error"] = str(remote_error)[:500]
        final = state in FINAL_STATES
        retry_busy(wz.update_wz_batch_job, job["id"], fields,
                   stamp=("completed_at",) if final else ())
        if not final:
            summary.pending += 1
            continue
        payload = None
        if result_file:
            payload = _fetch_results(db, job_client, job, result_file, results_dir,
                                     summary)
            if payload is None:
                continue
        if _settle(db, job, runs[job["run_id"]], state, payload, summary) and \
                job["task"] == "judge":
            settled.setdefault(job["run_id"], []).append(state)
    _finish_settled_runs(db, settled, summary, hold_runs=hold_runs)
    return summary


def _settle(db, job: dict, run: dict, state: str, payload: bytes | str | None,
            summary: PollSummary, force: bool = False) -> bool:
    """Settle a finished job by its task: WZ verdicts or contacts.

    Returns:
        True when the job was settled (resolved), False when it is held.
    """
    if job["task"] == "contacts":
        from enrichment.wz_classifier.contacts_batch import settle_contacts_job

        return settle_contacts_job(db, job, state, payload, summary, force=force)
    return settle_job(db, job, JudgeSettings.from_run(run), state, payload,
                      summary, force=force)


def settle_job(db, job: dict, settings: JudgeSettings, state: str,
               payload: bytes | None, summary: PollSummary,
               force: bool = False) -> bool:
    """Store a finished job's results and give its other requests an outcome.

    Args:
        db: The manager.
        job: The job row.
        settings: The run's settings (batch prices).
        state: The job's final remote state.
        payload: Its results file, or None when it has none.
        summary: Collects counts.
        force: Store even when too many lines are unreadable.

    Returns:
        Whether the job is resolved now; False while it is held.
    """
    wz = WzStore(db)
    if payload is not None and not collect_results(db, job, settings, state,
                                                   payload, summary, force=force):
        return False
    _settle_open(db, job, state, summary)
    if retry_busy(wz.resolve_wz_batch_job, job["id"]):
        summary.resolved += 1
        return True
    return False


def _finish_settled_runs(db, settled: dict[int, list[str]],
                         summary: PollSummary,
                         hold_runs: frozenset[int] | set[int] = frozenset()) -> None:
    """Finish every run whose jobs are all settled now.

    The run's latest submission note (:func:`submission_note`) decides
    whether it is done: websites still waiting for room in the key's batch
    queue keep it ``running``, a budget refusal or a halt ends it
    ``stopped`` (or the halt's status), and only a submission that left
    nothing behind lets it be ``completed``.

    A run another process works on (it holds the run's lock: a ``run``
    submitting, or ``--until-done`` between rounds) is left to that process,
    which finishes it itself; only the results are collected here.
    """
    wz = WzStore(db)
    runs = {run["id"]: run for run in wz.list_wz_runs()} if settled else {}
    for settled_run, states in settled.items():
        if settled_run in hold_runs:
            continue
        if wz.get_wz_batch_jobs(run_id=settled_run, unresolved_only=True,
                                task="judge"):
            continue
        run = runs.get(settled_run) or {}
        config_key = run.get("config_key")
        if config_key and not wz.try_lock_wz_run(config_key):
            summary.messages.append(
                f"run {settled_run}: every job is collected; another process "
                f"works on the run and finishes it")
            continue
        try:
            _finish_run(db, settled_run, states, run.get("notes"), summary)
        finally:
            if config_key:
                wz.unlock_wz_run(config_key)
    _thinking_note(summary)


def _finish_run(db, run_id: int, states: list[str], notes: str | None,
                summary: PollSummary) -> None:
    """Record how a run whose jobs are all settled ended (see above)."""
    wz = WzStore(db)
    last = last_submission(notes)
    waiting = int(last.get("waiting") or 0) + int(last.get("deferred") or 0)
    status = unfinished_status(last.get("halt"), bool(last.get("failed")),
                               int(last.get("refused") or 0), waiting)
    if status is None:
        summary.messages.append(
            f"run {run_id}: every job is collected, and {waiting:,} websites "
            f"still wait to be submitted; it stays running: the same 'run' "
            f"command (with --until-done) goes on")
        return
    if status == "completed":
        if any(state in RESULT_STATES for state in states):
            status = "completed"
        elif any(state in RELEASE_STATES or state == ABANDONED for state in states):
            status = "stopped"
        else:
            status = "failed"
    retry_busy(wz.finish_wz_run, run_id, status)
    summary.finished_runs.append((run_id, status))


def _thinking_note(summary: PollSummary) -> None:
    """Warn when responses spent thinking tokens against a budget of 0."""
    if summary.thinking_responses:
        summary.messages.append(
            f"{summary.thinking_responses} responses spent thinking tokens "
            f"although the run's thinking budget is 0: check that the Batch API "
            f"honours thinkingConfig")


@dataclass
class ParsedResults:
    """A results file, split into its lines.

    Attributes:
        lines: ``{key: line}``; the first line of a key wins.
        unreadable: Lines that are not JSON or carry no key.
        notes: Other remarks (a key that appears twice).
    """

    lines: dict[str, dict] = field(default_factory=dict)
    unreadable: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


def parse_result_lines(payload: bytes | str) -> ParsedResults:
    """Read a batch results file.

    Lines are split on ``\\n`` only, never with ``str.splitlines``: JSON
    strings may hold U+0085, U+2028 or U+2029 unescaped, and splitlines
    breaks a line there, which turned a paid answer into a "missing" line
    that was paid for again. A ``\\r`` before the newline is dropped.

    Args:
        payload: The downloaded JSONL.

    Returns:
        The lines, by key.
    """
    text = payload.decode("utf-8") if isinstance(payload, bytes) else payload
    parsed = ParsedResults()
    for number, raw in enumerate(text.split("\n"), 1):
        if raw.endswith("\r"):
            raw = raw[:-1]
        if not raw.strip():
            continue
        try:
            line = json.loads(raw)
        except ValueError:
            parsed.unreadable.append(f"line {number} is not JSON")
            continue
        key = line.get("key") if isinstance(line, dict) else None
        if not isinstance(key, str) or not key:
            parsed.unreadable.append(f"line {number} has no key")
        elif key in parsed.lines:
            parsed.notes.append(f"key {key} appears twice; the first line is used")
        else:
            parsed.lines[key] = line
    return parsed


def parse_rest_response(body: dict):
    """A result line's ``response`` as the object an interactive call returns.

    The interactive path converts the REST body and builds the SDK object
    through ``GenerateContentResponse._from_response``, which drops fields
    the installed SDK does not know. ``model_validate`` would refuse them
    (the SDK models are ``extra='forbid'``), so one field Google adds later
    would have turned every line into an error, recorded at $0 and paid
    for again on the next run. This takes the interactive route.

    Args:
        body: The line's ``response`` (REST JSON).

    Returns:
        A ``google.genai.types.GenerateContentResponse``.
    """
    from google.genai import types

    try:
        from google.genai.models import _GenerateContentResponse_from_mldev
    except ImportError:  # pragma: no cover - an SDK without the converter
        _GenerateContentResponse_from_mldev = None
    data = copy.deepcopy(body)
    if _GenerateContentResponse_from_mldev is not None:
        data = _GenerateContentResponse_from_mldev(data)
    return types.GenerateContentResponse._from_response(response=data, kwargs={})


def _doc_of(row: dict) -> PreparedDoc:
    """The document a stored request was made for, as ``read_reply`` needs it."""
    return PreparedDoc(
        website=row["website"], content_hash=row["content_hash"],
        language=row["language"], score_margin=row["score_margin"],
        candidates=[Candidate(code, _title(code), score)
                    for code, score in row["candidates"]])


def _line_error(error: object) -> str:
    """Render a result line's error status."""
    if isinstance(error, dict):
        code = error.get("code", "")
        status = error.get("status", "")
        message = error.get("message", "")
        return f"batch line error {code} {status}: {message}".strip()
    return f"batch line error: {error}"


@dataclass
class LineOutcome:
    """What one result line says.

    Attributes:
        result: The ``store_wz_results`` dict for the line's primary website.
        usage: Its token counts, when the line carried a response.
        cost: Its batch price.
        readable: False when the line's response or answer could not be read
            (a reason to hold the job, see :data:`MAX_UNREADABLE_SHARE`).
        retry_later: The line failed with a 5xx: the server failed and billed
            nothing, so its websites go back to the queue unattempted.
    """

    result: dict
    usage: object | None
    cost: float
    readable: bool
    retry_later: bool = False


def read_line(rows: list[dict], line: dict, settings: JudgeSettings) -> LineOutcome:
    """Read one result line for its key's websites.

    Args:
        rows: Every request row of the key, open or resolved.
        line: The result line.
        settings: The run's settings (batch prices).

    Returns:
        The outcome, its result built for the key's primary website.
    """
    primary = next((row for row in rows if row["is_primary"]), rows[0])
    error = line.get("error")
    response = line.get("response")
    if not error and response:
        try:
            parsed = parse_rest_response(response)
        except Exception as exc:  # noqa: BLE001 - one bad line, not a crash
            message = f"unreadable batch response: {type(exc).__name__}: {exc}"
            return LineOutcome(error_result(primary["website"],
                                            primary["content_hash"], message,
                                            primary["language"]), None, 0.0, False)
        result, usage, cost = read_reply(_doc_of(primary), parsed, settings)
        # An answer cut at max_output_tokens is a known failure of that one
        # document (a looping answer), not a sign the file format changed.
        readable = (result["outcome"] != "error"
                    or not str(result.get("error", "")).startswith(
                        "unreadable answer")
                    or finish_reason_of(parsed) == "MAX_TOKENS")
        return LineOutcome(result, usage, cost, readable)
    message = _line_error(error) if error else "batch line without a response"
    code = error.get("code") if isinstance(error, dict) else None
    return LineOutcome(error_result(primary["website"], primary["content_hash"],
                                    message, primary["language"]), None, 0.0, True,
                       retry_later=isinstance(code, int) and code >= 500)


def _items_for_key(open_rows: list[dict], outcome: LineOutcome) -> list[dict]:
    """``store_wz_batch_results`` items for a key's open websites.

    The line's tokens and cost go with the primary website's item only, so
    a poll that resumes after a crash, with the primary claimed already and
    duplicates still open, counts nothing twice. A line that failed with a
    5xx releases its websites: nothing was billed, so no attempt is spent.
    """
    if outcome.retry_later:
        return [{"website": row["website"], "outcome": "released", "result": None,
                 "server_error": True}
                for row in open_rows]
    result = outcome.result
    items = []
    for row in open_rows:
        if row["is_primary"]:
            usage = Usage()
            usage.add_tokens(outcome.usage, outcome.cost)
            usage.count(result["outcome"])
            items.append({"website": row["website"], "outcome": result["outcome"],
                          "result": result, "usage": usage.delta()})
        elif result["outcome"] in ("coded", "refused"):
            items.append({"website": row["website"], "outcome": result["outcome"],
                          "result": copy_verdict(result, row["website"]),
                          "usage": {"sites_reused": 1}})
        else:
            failed = error_result(row["website"], row["content_hash"],
                                  result.get("error") or "", row["language"])
            items.append({"website": row["website"], "outcome": "error",
                          "result": failed, "usage": {"sites_failed": 1}})
    return items


def _store_items(db, job: dict, items: list[dict], summary: PollSummary,
                 count_thinking: bool = False) -> None:
    """Store items in batches; count only what this poll claimed."""
    wz = WzStore(db)
    for batch in chunked(items, STORE_BATCH):
        claimed = retry_busy(wz.store_wz_batch_results, job["id"],
                             job["run_id"], batch)
        for item in batch:
            if item["website"] not in claimed:
                continue
            usage = item.get("usage") or {}
            summary.cost_usd += float(usage.get("cost_usd", 0.0))
            if count_thinking and usage.get("thinking_tokens"):
                summary.thinking_responses += 1
            if usage.get("sites_reused"):
                summary.reused += 1
            elif item["outcome"] == "coded":
                summary.coded += 1
            elif item["outcome"] == "refused":
                summary.refused += 1
            elif item["outcome"] == "released":
                summary.released += 1
                if item.get("server_error"):
                    summary.server_released += 1
            else:
                summary.errors += 1


def collect_results(db, job: dict, settings: JudgeSettings, state: str,
                    payload: bytes | str, summary: PollSummary,
                    force: bool = False) -> bool:
    """Store every open request of a job that has a line in its results.

    The whole file is read first. When more than
    :data:`MAX_UNREADABLE_SHARE` of the job's lines are unreadable (not JSON,
    no key, an unknown key, a response or an answer that cannot be read, but
    not one cut at MAX_TOKENS) or, for a succeeded job, missing, and at least
    :data:`MIN_HELD_LINES` of them, nothing is stored and the job is held for
    inspection: a systematic problem must not turn paid answers into errors
    that a resume pays for again. ``batch recollect JOB`` reads the saved
    file again, ``--force`` stores it anyway.

    Args:
        db: The manager.
        job: The job row.
        settings: The run's settings (batch prices).
        state: The job's final remote state.
        payload: The results file.
        summary: Collects counts.
        force: Store even above the threshold.

    Returns:
        False when the job is held, True otherwise.
    """
    wz = WzStore(db)
    parsed = parse_result_lines(payload)
    for note in parsed.notes:
        logger.warning("job %s results: %s", job["job_name"], note)
    rows_by_key: dict[str, list[dict]] = {}
    for row in wz.get_wz_batch_requests(job["id"], unresolved_only=False):
        rows_by_key.setdefault(row["request_key"], []).append(row)
    outcomes = {key: read_line(rows_by_key[key], line, settings)
                for key, line in parsed.lines.items() if key in rows_by_key}
    unknown = len(set(parsed.lines) - set(rows_by_key))
    unreadable = (len(parsed.unreadable) + unknown
                  + sum(1 for outcome in outcomes.values() if not outcome.readable))
    missing = (len(set(rows_by_key) - set(parsed.lines))
               if state in RESULT_STATES else 0)
    total = max(len(rows_by_key), len(parsed.lines) + len(parsed.unreadable), 1)
    share = (unreadable + missing) / total
    if (share > MAX_UNREADABLE_SHARE and unreadable + missing >= MIN_HELD_LINES
            and not force):
        message = (f"held: {unreadable} unreadable and {missing} missing of "
                   f"{total} result lines ({share:.0%} > "
                   f"{MAX_UNREADABLE_SHARE:.0%}); results saved at "
                   f"{job.get('results_path') or '?'}. Inspect them, then "
                   f"'batch recollect {job['id']}' (add --force to store anyway)")
        retry_busy(wz.update_wz_batch_job, job["id"], {"error": message})
        summary.held += 1
        summary.messages.append(f"job {job['id']} {message}")
        logger.error("job %s %s", job["id"], message)
        return False
    _give_up_on_server_failures(db, job["run_id"], rows_by_key, outcomes)
    items: list[dict] = []
    for key, rows in rows_by_key.items():
        outcome = outcomes.get(key)
        open_rows = [row for row in rows if row["resolved_at"] is None]
        if outcome is not None and open_rows:
            items.extend(_items_for_key(open_rows, outcome))
    count_thinking = (settings.thinking_budget == 0
                      and settings.thinking_level is None)
    _store_items(db, job, items, summary, count_thinking=count_thinking)
    return True


def _give_up_on_server_failures(db, run_id: int, rows_by_key: dict[str, list[dict]],
                                outcomes: dict[str, LineOutcome]) -> None:
    """Turn a 5xx line into an error once its website came back too often.

    Changes *outcomes* in place: a key whose primary website was released
    for a 5xx :data:`MAX_SERVER_RELEASES` - 1 times before gets an error
    result, which spends an attempt like any failed line.
    """
    wz = WzStore(db)
    failing = {key: next((row for row in rows_by_key[key] if row["is_primary"]),
                         rows_by_key[key][0])
               for key, outcome in outcomes.items() if outcome.retry_later}
    if not failing:
        return
    counts = retry_busy(wz.count_wz_server_releases, run_id,
                        [row["website"] for row in failing.values()])
    for key, primary in failing.items():
        times = counts.get(primary["website"], 0) + 1
        if times < MAX_SERVER_RELEASES:
            continue
        message = (f"{outcomes[key].result.get('error') or 'batch line error'}; "
                   f"the server failed this document {times} times")
        outcomes[key] = LineOutcome(
            error_result(primary["website"], primary["content_hash"], message,
                         primary["language"]), None, 0.0, True)


def _settle_open(db, job: dict, state: str, summary: PollSummary) -> None:
    """Give every request still open after a final state its outcome."""
    wz = WzStore(db)
    open_requests = wz.get_wz_batch_requests(job["id"], unresolved_only=True)
    if not open_requests:
        return
    if state in RELEASE_STATES:
        items = [{"website": row["website"], "outcome": "released", "result": None}
                 for row in open_requests]
    else:
        reason = ("missing from the batch results" if state in RESULT_STATES
                  else f"batch job {state}")
        items = [{"website": row["website"], "outcome": "error",
                  "result": error_result(row["website"], row["content_hash"],
                                         reason, row["language"]),
                  "usage": {"sites_failed": 1}}
                 for row in open_requests]
    _store_items(db, job, items, summary)


def find_job(db, reference: str) -> dict:
    """A job by local id, ``batches/...`` name or display name.

    Raises:
        ValueError: No such job.
    """
    wz = WzStore(db)
    job = next((row for row in wz.get_wz_batch_jobs()
                if reference in (str(row["id"]), row["job_name"],
                                 row["display_name"])), None)
    if job is None:
        raise ValueError(f"no batch job {reference!r}")
    return job


def recollect_job(db, reference: str, *, force: bool = False) -> PollSummary:
    """Read a job's saved results again and settle it.

    For a job the poll held (too many unreadable lines) after the cause was
    understood or fixed, or with ``force`` to store what is readable anyway.
    Nothing is downloaded and nothing is paid.

    Args:
        db: The manager.
        reference: Which job.
        force: Store even above :data:`MAX_UNREADABLE_SHARE`.

    Returns:
        What happened.

    Raises:
        ValueError: No such job, it is resolved already, or no intact saved
            results exist for it.
    """
    wz = WzStore(db)
    job = find_job(db, reference)
    if job["resolved_at"] is not None:
        raise ValueError(f"job {job['id']} is resolved already ({job['state']})")
    if job["state"] not in FINAL_STATES:
        raise ValueError(f"job {job['id']} has not finished ({job['state']}); "
                         f"use 'batch poll'")
    payload = load_saved_results(job)
    if payload is None:
        raise ValueError(f"job {job['id']} has no intact saved results "
                         f"({job.get('results_path') or 'none recorded'}); "
                         f"'batch poll' downloads them")
    run = next(row for row in wz.list_wz_runs() if row["id"] == job["run_id"])
    summary = PollSummary(jobs=1)
    if _settle(db, job, run, job["state"], payload, summary, force=force) and \
            job["task"] == "judge":
        _finish_settled_runs(db, {job["run_id"]: [job["state"]]}, summary)
    return summary


def abandon_job(db, reference: str, *, force: bool = False) -> str:
    """Give up on a job: its open requests go back to the queue, unattempted.

    For a job whose results can never be downloaded; without this its
    websites would stay in flight forever.

    Args:
        db: The manager.
        reference: Which job.
        force: Abandon a job that is still running at Google too. Its answers
            are then paid for and thrown away; cancel it first if you can.

    Returns:
        What happened.

    Raises:
        ValueError: No such job, or it is still running and *force* is off.
    """
    job = find_job(db, reference)
    if job["resolved_at"] is not None:
        return f"job {job['id']} is resolved already ({job['state']})"
    if job["job_name"] and job["state"] not in FINAL_STATES and not force:
        raise ValueError(f"job {job['id']} is still {job['state']} at Google: "
                         f"'batch cancel {job['id']}' first, or --force "
                         f"(its answers would be paid for and lost)")
    released = release_job(db, job["id"], job["run_id"], ABANDONED,
                           "abandoned by the user")
    summary = PollSummary()
    if job["task"] == "judge":
        _finish_settled_runs(db, {job["run_id"]: [ABANDONED]}, summary)
    finished = "".join(f"; run {run_id} finished: {status}"
                       for run_id, status in summary.finished_runs)
    return (f"job {job['id']} abandoned; {released} requests are back in the "
            f"queue{finished}")


def _find_remote(client, display_name: str):
    """Look for the remote job carrying *display_name*.

    Args:
        client: Gemini client.
        display_name: The job's unique display name.

    Returns:
        ``(job or None, complete)``. ``complete`` is False when the listing
        stopped at :data:`MAX_LISTED_JOBS`, so not finding it proves nothing.

    Raises:
        Exception: The listing failed. The caller must not conclude that the
            job does not exist.
    """
    for seen, remote in enumerate(client.batches.list(config={"page_size": 100}),
                                  1):
        if getattr(remote, "display_name", None) == display_name:
            return remote, True
        if seen >= MAX_LISTED_JOBS:
            return None, False
    return None, True


def _recover(db, keys: GeminiKeys, job: dict, now: datetime, summary: PollSummary,
             config_key: str | None = None) -> None:
    """Find or release a job whose remote name was never recorded.

    A job is released only when Google provably does not have it: it never
    got as far as an upload, or a complete listing does not show it. A failed
    or truncated listing leaves it in flight, because releasing a job that
    exists would submit and pay for its documents twice.

    Nor while another process holds the run's lock: it may be creating the
    job right now (a PC that slept for hours between recording the job and
    creating it), and a release would let the documents be submitted twice.

    Args:
        db: The manager.
        keys: The Gemini entries.
        job: The job row.
        now: Current time.
        summary: Collects messages and counts.
        config_key: The run's ``config_key``, for its lock.
    """
    wz = WzStore(db)
    created = job["created_at"]
    if created.tzinfo is None:
        created = created.replace(tzinfo=timezone.utc)
    if now - created < ORPHAN_AFTER:
        summary.messages.append(
            f"job {job['id']} has no remote name yet (being submitted?); skipped")
        return
    if config_key and not wz.try_lock_wz_run(config_key):
        summary.messages.append(
            f"job {job['id']} has no remote name, and another process works on "
            f"its run (it may be creating it right now); left to that process")
        return
    try:
        _recover_unlocked(db, keys, job, summary)
    finally:
        if config_key:
            wz.unlock_wz_run(config_key)


def _recover_unlocked(db, keys: GeminiKeys, job: dict, summary: PollSummary) -> None:
    """:func:`_recover` once nobody else can be creating the job."""
    if job["input_file"] and not _provably_absent(db, keys, job, summary):
        return
    released = release_job(db, job["id"], job["run_id"], ABANDONED,
                           "never created at Google")
    summary.released += released
    summary.messages.append(f"job {job['id']} never reached Google; "
                            f"{released} requests are back in the queue")


def _provably_absent(db, keys: GeminiKeys, job: dict, summary: PollSummary) -> bool:
    """Look for a job without a remote name at Google, with the key(s) that may own it.

    Returns:
        True when Google provably does not have it (every complete listing
        of every key that may own it lacks it), so it may be released.
    """
    wz = WzStore(db)
    candidates = keys.clients_for(job.get("key_fp"))
    if not candidates:
        summary.messages.append(_KEY_MISSING.format(job=job["id"]))
        return False
    for fp, client in candidates:
        try:
            remote, complete = _find_remote(client, job["display_name"])
        except Exception as exc:  # noqa: BLE001 - try again on the next poll
            _raise_if_refused(exc, "listing the batch jobs")
            summary.messages.append(
                f"job {job['id']}: could not list the batch jobs at Google "
                f"({type(exc).__name__}: {exc}); it stays in flight until a "
                f"listing works")
            return False
        if remote is not None:
            retry_busy(wz.update_wz_batch_job, job["id"],
                       {"job_name": remote.name, "state": state_name(remote.state),
                        "key_fp": fp}, stamp=("submitted_at",))
            summary.messages.append(f"job {job['id']} found at Google as "
                                    f"{remote.name}; the next poll collects it")
            return False
        if not complete:
            summary.messages.append(
                f"job {job['id']} is not among the {MAX_LISTED_JOBS} newest jobs "
                f"at Google; it stays in flight. 'batch abandon {job['id']}' "
                f"once you are sure it does not exist")
            return False
    return True


def cancel_job(db, client, reference: str) -> str:
    """Cancel a job by local id, ``batches/...`` name or display name.

    Args:
        db: The manager.
        client: The Gemini entries (or one client); the job is cancelled
            with the key that created it.
        reference: Which job.

    Returns:
        What happened.

    Raises:
        ValueError: No such job.
    """
    wz = WzStore(db)
    job = find_job(db, reference)
    if job["resolved_at"] is not None:
        return f"job {job['id']} is resolved already ({job['state']})"
    if job["job_name"]:
        found = _get_remote(db, as_keys(client), job)
        if found is None:
            return _KEY_MISSING.format(job=job["id"])
        found[0].batches.cancel(name=job["job_name"])
        retry_busy(wz.update_wz_batch_job, job["id"],
                   {"state": "JOB_STATE_CANCELLING"})
        return (f"cancel requested for {job['job_name']}; 'batch poll' releases "
                f"its open requests once Google reports it cancelled (lines "
                f"already answered are still stored)")
    released = release_job(db, job["id"], job["run_id"], ABANDONED,
                           "cancelled before it reached Google")
    return f"job {job['id']} never reached Google; {released} requests released"


def refresh_states(db, client, jobs: list[dict]) -> None:
    """Update the remote state of open jobs, without collecting results."""
    wz = WzStore(db)
    keys = as_keys(client)
    for job in jobs:
        if job["resolved_at"] is not None or not job["job_name"]:
            continue
        try:
            found = _get_remote(db, keys, job)
        except Exception as exc:  # noqa: BLE001 - status is informational
            logger.warning("could not read %s: %s", job["job_name"], exc)
            continue
        if found is None:
            logger.warning(_KEY_MISSING.format(job=job["id"]))
            continue
        remote = found[1]
        state = state_name(remote.state)
        if state != job["state"]:
            retry_busy(wz.update_wz_batch_job, job["id"], {"state": state})
            job["state"] = state


# =========================================================================
# Unattended: round after round until the queue is empty
# =========================================================================

@dataclass
class UntilDoneSummary:
    """What ``run --until-done`` did.

    Attributes:
        run_id: The run.
        rounds: Every submission, in order.
        polls: Polls made while waiting.
        coded: Verdicts the polls stored, coded (all runs polled).
        refused: Verdicts the polls stored, refused.
        errors: Error results the polls stored.
        released: Requests the polls sent back unattempted.
        server_released: Of those, the ones whose line failed with a 5xx.
        contacts_read: Contacts reads the polls stored.
        contacts_failed: Failed contacts reads the polls stored.
        batch_usd: Batch price of the responses the polls stored.
        spent_usd: What the budget counts as spent: embedding, and the
            actual cost of the jobs it collected (those of earlier
            invocations included, see *open_reserved_usd*).
        reserved_usd: Worst case of the jobs still open at the end.
        open_reserved_usd: Worst case of the run's jobs still open from
            earlier invocations, held against this budget at the start.
        status: How the run stands: ``completed``, ``running`` (jobs left
            at Google, or websites waiting) or the status it was finished
            with.
        reason: Why it stopped before the queue was empty, if it did.
        messages: Notes for the user.
    """

    run_id: int
    rounds: list[SubmitSummary] = field(default_factory=list)
    polls: int = 0
    coded: int = 0
    refused: int = 0
    errors: int = 0
    released: int = 0
    server_released: int = 0
    contacts_read: int = 0
    contacts_failed: int = 0
    batch_usd: float = 0.0
    spent_usd: float = 0.0
    reserved_usd: float = 0.0
    open_reserved_usd: float = 0.0
    status: str = "running"
    reason: str = ""
    messages: list[str] = field(default_factory=list)

    def add_poll(self, poll: PollSummary) -> None:
        """Count one poll."""
        self.polls += 1
        self.coded += poll.coded
        self.refused += poll.refused
        self.errors += poll.errors
        self.released += poll.released
        self.server_released += poll.server_released
        self.contacts_read += poll.contacts_read
        self.contacts_failed += poll.contacts_failed
        self.batch_usd += poll.cost_usd

    @property
    def stored(self) -> int:
        """Answers stored so far, verdicts and contacts alike."""
        return (self.coded + self.refused + self.errors + self.contacts_read
                + self.contacts_failed)


def _settle_ledger(db, run_id: int | None, ledger: Ledger, own: dict[int, float]) -> None:
    """Replace the worst case of settled jobs by what they actually cost.

    Args:
        db: The manager.
        run_id: The run, or None when *own* holds jobs of several runs.
        ledger: The invocation's budget ledger.
        own: ``{job id: worst case reserved}`` of this invocation's jobs not
            settled yet; settled ones are removed.
    """
    wz = WzStore(db)
    if not own:
        return
    rows = {row["id"]: row for row in wz.get_wz_batch_jobs(run_id=run_id)}
    for job_id, worst in list(own.items()):
        row = rows.get(job_id)
        if row is None or row["resolved_at"] is None:
            continue
        ledger.release(worst)
        ledger.spend(float(row["actual_usd"]))
        del own[job_id]


def submit_until_done(db, run_id: int, settings: JudgeSettings, resources: Resources,
                      client, embedder, websites: Sequence[str], *,
                      budget_usd: float | None, job_size: int = DEFAULT_JOB_SIZE,
                      max_enqueued_tokens: int | None = DEFAULT_MAX_ENQUEUED_TOKENS,
                      interval: float = DEFAULT_POLL_INTERVAL,
                      stop_event: threading.Event | None = None,
                      policy: RetryPolicy | None = None, host: str | None = None,
                      results_dir: str | Path | None = None,
                      renderer: RequestRenderer | None = None) -> UntilDoneSummary:
    """Submit, poll and submit again until the run's queue is empty.

    Each round is :func:`submit_run`: what fits the key's batch queue goes,
    the rest waits. Then the poll runs every *interval* seconds until a job
    of the model finishes (room in the queue) or this run's jobs are all
    collected, and the next round goes. The budget covers all rounds: a job
    holds its worst case until it is collected, then its actual cost. The
    run's jobs still open from an earlier invocation (a crash, a Ctrl+C)
    are held against it from the start (:func:`reserve_open_jobs`).

    Stops when the queue is empty and every job is collected
    (``completed``), on Ctrl+C (jobs already submitted keep running at
    Google; ``batch poll`` collects them), when the budget refuses a job
    and nothing is in flight to free money, when a submission fails or
    halts, after :data:`MAX_QUOTA_REFUSALS` quota refusals in a row with
    nothing of the model in the queue, or after :data:`MAX_SERVER_ROUNDS`
    rounds in a row that stored nothing but 5xx releases. After a quota
    refusal the next round asks for half the room, waiting longer each time;
    each round Google takes a job in doubles it again, up to the full cap.

    Args:
        db: A connected manager with the WZ tables.
        run_id: The run (``execution_mode = batch``).
        settings: Judge settings, ``mode='batch'``.
        resources: Template and index.
        client: ``google.genai.Client``.
        embedder: Embedder for retrieval misses.
        websites: The sample.
        budget_usd: Cap over all rounds together.
        job_size: Lines per job.
        max_enqueued_tokens: The key's batch enqueued-token limit for the
            model, or None for no cap.
        interval: Seconds between polls.
        stop_event: Set (Ctrl+C) to stop submitting and waiting.
        policy: Backoff for rate-limited embedding calls.
        host: This PC.
        results_dir: Where downloaded results are kept.
        renderer: Request renderer; built when omitted.

    Returns:
        What happened.
    """
    wz = WzStore(db)
    stop_event = stop_event or threading.Event()
    ledger = Ledger(budget_usd)
    own = reserve_open_jobs(db, run_id, ledger)
    summary = UntilDoneSummary(run_id=run_id,
                               open_reserved_usd=sum(own.values()))
    own_renderer = renderer is None
    renderer = renderer or RequestRenderer()
    try:
        final = _rounds(db, run_id, settings, resources, client, embedder,
                        websites, budget_usd=budget_usd, job_size=job_size,
                        cap=max_enqueued_tokens, interval=interval,
                        stop_event=stop_event, policy=policy, host=host,
                        results_dir=results_dir, renderer=renderer, ledger=ledger,
                        own=own, summary=summary)
    except BatchAccessError as exc:
        summary.reason, final = str(exc), "failed"
        logger.error("stopping: %s", exc)
    finally:
        if own_renderer:
            renderer.close()
        try:
            _settle_ledger(db, run_id, ledger, own)
        except Exception as exc:  # noqa: BLE001 - never mask the real error
            logger.warning("could not settle the budget ledger: %s", exc)
        summary.spent_usd = ledger.spent_usd
        summary.reserved_usd = ledger.reserved_usd
    open_jobs = wz.get_wz_batch_jobs(run_id=run_id, unresolved_only=True,
                                     task="judge")
    if final is not None and final != "completed":
        # The poll that collects the last job reads this and ends the run
        # the same way.
        last = summary.rounds[-1] if summary.rounds else SubmitSummary(run_id)
        stop_note = SubmitSummary(run_id=run_id, waiting=last.waiting,
                                  deferred=last.deferred, refused=last.refused,
                                  halt=Halt(final, summary.reason))
        retry_busy(wz.append_wz_run_notes, run_id,
                   submission_note(stop_note, host))
    if final is not None and not open_jobs:
        retry_busy(wz.finish_wz_run, run_id, final)
        summary.status = final
    return summary


def _rounds(db, run_id: int, settings: JudgeSettings, resources: Resources,
            client, embedder, websites: Sequence[str], *, budget_usd: float | None,
            job_size: int, cap: int | None, interval: float,
            stop_event: threading.Event, policy: RetryPolicy | None,
            host: str | None, results_dir: str | Path | None,
            renderer: RequestRenderer, ledger: Ledger, own: dict[int, float],
            summary: UntilDoneSummary,
            submit: Callable[[int | None], SubmitSummary] | None = None,
            task: str = "judge", hold_run: bool = True) -> str | None:
    """The rounds of :func:`submit_until_done` and of the contacts stage.

    Args:
        submit: Makes one submission at a token cap; WZ's :func:`submit_run`
            when None.
        task: Whose jobs are this loop's (``judge`` or ``contacts``).
        hold_run: Polls leave the run's status alone (the WZ loop finishes
            it itself; the contacts loop never touches it).

    Returns:
        The status to finish the run with, or None to leave it running.

    Raises:
        BatchAccessError: The API refused the key.
    """
    wz = WzStore(db)
    if submit is None:
        def submit(cap_now: int | None) -> SubmitSummary:
            return submit_run(
                db, run_id, settings, resources, client, embedder, websites,
                budget_usd=budget_usd, job_size=job_size,
                max_enqueued_tokens=cap_now, stop_event=stop_event,
                policy=policy, host=host, renderer=renderer, ledger=ledger,
                finish=False)
    full_cap = cap
    refusals = 0
    server_rounds = 0
    final: str | None = None
    while True:
        if stop_event.is_set():
            summary.reason, final = "interrupted", "stopped"
            break
        current = submit(cap)
        summary.rounds.append(current)
        for job in current.jobs:
            if job.state not in NOT_QUEUED:
                own[job.job_id] = job.worst_case_usd
        logger.info("round %d: %d job(s), %d websites submitted, %d waiting, "
                    "%d refused by the budget", len(summary.rounds),
                    sum(1 for job in current.jobs if job.state not in NOT_QUEUED),
                    sum(job.websites for job in current.jobs
                        if job.state not in NOT_QUEUED),
                    current.waiting, current.refused_websites)
        if current.halt is not None:
            summary.reason, final = current.halt.reason, current.halt.status
            break
        if any(job.state == SUBMIT_FAILED for job in current.jobs):
            failed = next(job for job in current.jobs
                          if job.state == SUBMIT_FAILED)
            summary.reason, final = failed.error, "failed"
            break
        ours = wz.get_wz_batch_jobs(run_id=run_id, unresolved_only=True,
                                    task=task)
        if not ours and not (current.waiting or current.refused
                             or current.deferred):
            final = "completed"
            break
        in_flight = in_flight_jobs(db, settings.model)
        if current.quota_refused and not in_flight:
            refusals += 1
            if refusals >= MAX_QUOTA_REFUSALS:
                summary.reason = (f"Google refused {refusals} jobs in a row "
                                  f"with nothing of this database in the "
                                  f"key's batch queue")
                final = "quota_exhausted"
                break
            # Our estimate is low, or jobs this database does not know
            # use the queue: ask for less, and wait longer each time.
            cap = max(1, cap // 2) if cap is not None else None
            delay = min(MAX_QUOTA_BACKOFF, max(1.0, interval) * 2 ** refusals)
            asking = f"a cap of {cap:,} tokens" if cap is not None else "no cap"
            summary.messages.append(
                f"round {len(summary.rounds)}: Google refused the job although "
                f"nothing of this database is in the key's batch queue; next "
                f"round in {delay:.0f}s with {asking}")
            logger.warning(summary.messages[-1])
            if stop_event.wait(delay):
                summary.reason, final = "interrupted", "stopped"
                break
            continue
        if any(job.state not in NOT_QUEUED for job in current.jobs):
            # Google took a job: grow the room back toward the full cap, so
            # a passing squeeze (another tool's jobs on the key) does not
            # halve every later round for good, while a key whose real
            # limit is lower is not refused at the full cap every round.
            refusals = 0
            if cap is not None and full_cap is not None:
                cap = min(full_cap, cap * 2)
        if not in_flight:
            # Nothing at Google can finish and free room or money.
            if ours:
                summary.reason = (f"{len(ours)} job(s) of this run finished "
                                  f"but are not collected (held, or their "
                                  f"results do not download): see 'batch "
                                  f"status' and 'batch recollect'")
            elif current.refused:
                summary.reason = ("the budget is spent: raise --budget-usd "
                                  "and run again")
                final = "stopped"
            else:
                summary.reason = "nothing in flight and nothing submitted"
                final = "stopped"
            break
        stored_before = summary.stored
        server_before = summary.server_released
        if not _wait_for_progress(db, client, run_id, settings.model, interval,
                                  stop_event, results_dir, ledger, own, summary,
                                  task=task, hold_run=hold_run):
            summary.reason, final = "interrupted", "stopped"
            break
        if summary.stored > stored_before:
            server_rounds = 0
        elif summary.server_released > server_before:
            server_rounds += 1
            if server_rounds >= MAX_SERVER_ROUNDS:
                summary.reason = (
                    f"{server_rounds} rounds in a row came back with nothing "
                    f"but 5xx line errors: Google's batch backend is failing; "
                    f"the documents went back unattempted, run again later")
                final = "stopped"
                break
    return final


def _wait_for_progress(db, client, run_id: int, model: str, interval: float,
                       stop_event: threading.Event,
                       results_dir: str | Path | None, ledger: Ledger,
                       own: dict[int, float], summary, task: str = "judge",
                       hold_run: bool = True) -> bool:
    """Poll until there is room for the next round.

    Returns once a job of the model left the key's batch queue (finished at
    Google), this run's jobs are all collected, or nothing of the model is
    in flight any more.

    *task* names whose jobs count as this run's; with *hold_run* the
    poll leaves the run's status to the caller (the WZ loop finishes it
    itself; the contacts loop never does).

    Returns:
        False when the stop event was set while waiting.
    """
    wz = WzStore(db)
    before_tokens = enqueued_tokens(db, model)
    before_open = len(wz.get_wz_batch_jobs(run_id=run_id, unresolved_only=True,
                                           task=task))
    held = {run_id} if hold_run else set()
    while True:
        if stop_event.wait(max(0.0, interval)):
            return False
        polled = poll_jobs(db, client, results_dir=results_dir, hold_runs=held)
        summary.add_poll(polled)
        for message in polled.messages:
            logger.info("poll: %s", message)
        _settle_ledger(db, run_id, ledger, own)
        logger.info("poll %d: %d job(s) still running; stored coded %d, refused %d, "
                    "errors %d; spent $%.4f, $%.2f reserved", summary.polls,
                    polled.pending, polled.coded, polled.refused, polled.errors,
                    ledger.spent_usd, ledger.reserved_usd)
        open_now = len(wz.get_wz_batch_jobs(run_id=run_id, unresolved_only=True,
                                            task=task))
        tokens_now = enqueued_tokens(db, model)
        if tokens_now < before_tokens or open_now < before_open or not tokens_now:
            return True


# =========================================================================
# Output and command line
# =========================================================================

def format_submit(summary: SubmitSummary) -> str:
    """Render :func:`submit_run`'s result."""
    lines = [f"batch     run {summary.run_id}: {summary.lines} lines for "
             f"{summary.websites} websites prepared; reused {summary.reused}, "
             f"errors without a request {summary.failed}, deferred (in an "
             f"earlier job) {summary.deferred}; embedding ${summary.embed_usd:.4f}"]
    if summary.cap_tokens is not None:
        lines.append(f"  key's batch queue: ~{summary.enqueued_tokens:,} tokens of "
                     f"this model in flight before, ~{summary.submitted_tokens:,} "
                     f"submitted now; cap {summary.cap_tokens:,} "
                     f"({ENQUEUED_HEADROOM:.0%} of --max-enqueued-tokens)")
    for job in summary.jobs:
        lines.append(f"  job {job.job_id} {job.job_name or job.display_name}: "
                     f"{job.lines} lines, {job.websites} websites, ~{job.tokens:,} "
                     f"tokens, worst case ${job.worst_case_usd:.2f}, expected "
                     f"~${job.expected_usd:.2f} [{job.state}]"
                     + (f" {job.error}" if job.error else ""))
    for lines_left, websites, worst in summary.refused:
        lines.append(f"  NOT submitted: {lines_left} lines ({websites} websites), "
                     f"worst case ${worst:.2f} - raise --budget-usd and run again")
    if summary.waiting:
        lines.append(f"  WAITING: {summary.waiting:,} websites stay in the queue, "
                     f"unattempted, until the key's batch queue has room: "
                     f"'run ... --until-done' submits them as running jobs finish")
    if summary.halt is not None:
        lines.append(f"  stopped early: {summary.halt.reason}")
    if any(job.job_name for job in summary.jobs):
        lines.append("  results: python -m enrichment.wz_classifier.batch batch "
                     "poll --wait --config ...")
    lines.append(f"status    {summary.status}"
                 + (" (websites wait for room in the batch queue)"
                    if summary.status == "running" and summary.waiting else ""))
    return "\n".join(lines)


def format_until_done(summary: UntilDoneSummary) -> str:
    """Render :func:`submit_until_done`'s result."""
    jobs = [job for current in summary.rounds for job in current.jobs]
    queued = [job for job in jobs if job.state not in NOT_QUEUED]
    refusals = sum(1 for job in jobs if job.state == QUOTA_REFUSED)
    lines = [f"batch     run {summary.run_id}: {len(summary.rounds)} round(s), "
             f"{len(queued)} job(s) for {sum(job.websites for job in queued):,} "
             f"websites ({refusals} refused by Google's quota); {summary.polls} "
             f"poll(s) stored coded {summary.coded:,}, refused {summary.refused:,}, "
             f"errors {summary.errors:,}, released {summary.released:,}"]
    lines.append(f"cost      ${summary.spent_usd:.4f} spent (embedding and "
                 f"collected jobs), ${summary.reserved_usd:.2f} still reserved "
                 f"for jobs at Google")
    lines.extend(f"  {message}" for message in summary.messages)
    last = summary.rounds[-1] if summary.rounds else None
    if summary.status != "completed":
        if summary.reason:
            lines.append(f"  stopped: {summary.reason}")
        if last is not None and last.waiting:
            lines.append(f"  {last.waiting:,} websites still wait in the queue: "
                         f"the same command goes on")
        if summary.reserved_usd:
            lines.append("  jobs still at Google: python -m "
                         "enrichment.wz_classifier.batch batch poll --wait "
                         "--config ...")
    lines.append(f"status    {summary.status}")
    return "\n".join(lines)


def format_poll(summary: PollSummary) -> str:
    """Render :func:`poll_jobs`'s result."""
    lines = [f"poll      {summary.jobs} open jobs: {summary.pending} still running, "
             f"{summary.resolved} settled, {summary.held} held; stored coded "
             f"{summary.coded}, refused {summary.refused}, errors {summary.errors}, "
             f"reused {summary.reused}, released {summary.released}; "
             f"${summary.cost_usd:.4f} at batch price"]
    lines.extend(f"  {message}" for message in summary.messages)
    lines.extend(f"  run {run_id} finished: {status}"
                 for run_id, status in summary.finished_runs)
    return "\n".join(lines)


def format_jobs(jobs: list[dict]) -> str:
    """Render batch jobs as a table."""
    if not jobs:
        return "no batch jobs"
    lines = [f"{'job':>4} {'run':>4} {'task':<8} {'model':<22} "
             f"{'state':<28} {'lines':>6} {'sites':>6} "
             f"{'open':>6} {'tokens':>10}  {'worst':>8} {'expect':>8} "
             f"{'actual':>8}  submitted"]
    for job in jobs:
        submitted = (job["submitted_at"].strftime("%Y-%m-%d %H:%M")
                     if job["submitted_at"] else "-")
        tokens = job.get("estimated_tokens")
        shown = f"{tokens:,}" if tokens is not None else f"<{job_tokens(job):,}"
        lines.append(
            f"{job['id']:>4} {job['run_id']:>4} {job['task']:<8} "
            f"{job['model'] or '':<22} {job['state']:<28} "
            f"{job['request_count']:>6} {job['website_count']:>6} "
            f"{job['open_requests']:>6} {shown:>10}  ${job['worst_case_usd']:>7.2f} "
            f"${job['estimated_usd']:>7.2f} ${job['actual_usd']:>7.4f}  {submitted}"
            + (f"  {job['job_name']}" if job["job_name"] else ""))
    return "\n".join(lines)


def command_batch(args, config) -> int:
    """``batch status | poll | cancel | recollect | abandon``.

    Args:
        args: Parsed arguments.
        config: The read-only configuration.

    Returns:
        Exit code.
    """
    from enrichment.wz_classifier.batch import (
        _StopOnInterrupt,
        make_keys,
        open_database,
    )

    db = open_database(config, args.db_name)
    wz = WzStore(db)
    try:
        if not wz.wz_tables_exist():
            print("no WZ tables in this database: nothing was submitted here")
            return 0
        if args.batch_command == "status":
            jobs = wz.get_wz_batch_jobs(run_id=args.run,
                                        unresolved_only=not args.all)
            refresh_states(db, make_keys(config), jobs)
            print(format_jobs(jobs))
            return 0
        if args.batch_command in ("recollect", "abandon"):
            try:
                if args.batch_command == "recollect":
                    summary = recollect_job(db, args.job, force=args.force)
                    print(format_poll(summary))
                    return 0 if not summary.held else 1
                print(abandon_job(db, args.job, force=args.force))
                return 0
            except ValueError as exc:
                print(exc)
                return 1
        client = make_keys(config)
        if args.batch_command == "cancel":
            try:
                print(cancel_job(db, client, args.job))
            except ValueError as exc:
                print(exc)
                return 1
            return 0
        stop = threading.Event()
        with _StopOnInterrupt(stop):
            while True:
                try:
                    summary = poll_jobs(db, client, run_id=args.run,
                                        results_dir=args.results_dir)
                except BatchAccessError as exc:
                    print(exc)
                    return 1
                print(format_poll(summary))
                left = wz.get_wz_batch_jobs(run_id=args.run, unresolved_only=True)
                # Only jobs still running at Google are worth waiting for; a
                # held or freshly orphaned job needs a person or an hour.
                if not args.wait or not summary.pending or stop.is_set():
                    break
                print(f"{summary.pending} job(s) still running; next poll in "
                      f"{max(1.0, args.interval):.0f}s (Ctrl+C to stop waiting)")
                if stop.wait(max(1.0, args.interval)):
                    break
        return 0 if not left else 1
    finally:
        db.disconnect()
