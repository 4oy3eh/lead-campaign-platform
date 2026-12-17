#!/usr/bin/env python3
"""The contacts stage of a run: CEO, e-mail and address, read separately.

After the WZ stage has verdicts, this stage sends one short request per
distinct Impressum to a cheap model (default gemini-2.5-flash-lite): the rules
of ``prompts/wz_contacts.txt`` and the site's condensed Impressum, nothing of
the WZ prompt. The answer goes into ``wz_site_results.contacts`` only, so the
WZ verdicts, codes, pointers, attempts and counters never move. Its spend is
counted in the run's ``contacts_*`` counters.

This module holds what both execution modes share (:class:`ContactsSettings`,
:class:`ContactsSource`, reading an answer) and the interactive mode
(:class:`InteractiveContacts`); ``contacts_batch.py`` sends the same requests
through the Gemini Batch API.
"""
from __future__ import annotations

import logging
import threading
import time
from collections import deque
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import dataclass, field

from database.wz import WzStore
from enrichment.wz_classifier.batch import (
    FATAL,
    INTERRUPTED,
    JUDGE_MODELS,
    MAX_BUSY_IN_A_ROW,
    MAX_CONSECUTIVE_FAILURES,
    MAX_WORKERS,
    MODEL_DEFAULT_TEMPERATURE,
    NOT_SENT,
    PROMPT_OVERHEAD_TOKENS,
    QUEUE_CHUNK,
    RATE_LIMITED,
    SERVER_BUSY,
    STORE_BATCH,
    JudgeSettings,
    Ledger,
    PreparedDoc,
    RetryPolicy,
    TokenUsage,
    billed_on_failure,
    call_judge,
    chunked,
    clean_text,
    finish_reason_of,
    retry_busy,
    text_of,
    text_sha256,
    usage_of,
)
from enrichment.wz_classifier.contacts import (
    CONTACTS_MAX_OUTPUT_TOKENS,
    CONTACTS_OUTPUT_TOKENS,
    CONTACTS_PROMPT_PATH,
    CONTACTS_PROMPT_TOKENS,
    build_contacts_prompt,
    contacts_schema,
    impressum_sha256,
    nothing_found,
    parse_contacts,
)

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ContactsSettings:
    """How the contacts stage asks: model, mode and prompt.

    Attributes:
        generation: The request settings (model, thinking off or minimal,
            temperature, 512 output tokens, execution mode); reuses the
            judge's request building and pricing.
        template: ``prompts/wz_contacts.txt`` as read.
        recorded_sha256: The prompt sha256 a batch job recorded; used instead
            of hashing *template* when reading that job's answers.
    """

    generation: JudgeSettings
    template: str
    recorded_sha256: str = ""

    @classmethod
    def build(cls, model: str, mode: str, template: str) -> ContactsSettings:
        """Settings for *model*: no thinking, deterministic where it can be.

        Raises:
            ValueError: The model has no recorded price or controls.
        """
        spec = JUDGE_MODELS.get(model)
        if spec is None:
            raise ValueError(f"no price recorded for contacts model {model!r}")
        if spec.thinking_budget:
            generation = JudgeSettings(model=model, thinking_budget=0,
                                       temperature=0.0, mode=mode,
                                       max_output_tokens=CONTACTS_MAX_OUTPUT_TOKENS)
        else:
            generation = JudgeSettings(model=model, thinking_level="minimal",
                                       temperature=MODEL_DEFAULT_TEMPERATURE,
                                       mode=mode,
                                       max_output_tokens=CONTACTS_MAX_OUTPUT_TOKENS)
        generation.check()
        return cls(generation=generation, template=template)

    @property
    def model(self) -> str:
        """The model asked."""
        return self.generation.model

    @property
    def mode(self) -> str:
        """``interactive`` or ``batch``: decides the price."""
        return self.generation.mode

    @classmethod
    def for_job(cls, job: dict) -> ContactsSettings:
        """The settings a contacts batch job was submitted with."""
        settings = cls.build(job["model"], "batch", "")
        return cls(generation=settings.generation, template="",
                   recorded_sha256=job.get("prompt_sha256") or "")

    @property
    def prompt_sha256(self) -> str:
        """sha256 of the prompt template as read (or as the job recorded)."""
        return self.recorded_sha256 or text_sha256(self.template)

    @property
    def expected_usd(self) -> float:
        """Typical cost of one request, at the tokens measured on 474 sites."""
        price = self.generation.price
        return (CONTACTS_PROMPT_TOKENS * price.input
                + CONTACTS_OUTPUT_TOKENS * price.output) / 1_000_000

    def config_for(self, doc: PreparedDoc):
        """The request configuration: the contacts schema, never the WZ one."""
        return self.generation.generation_config(contacts_schema())

    def cost_usd(self, usage: TokenUsage) -> float:
        """What one answer costs at this mode's price."""
        return self.generation.cost_usd(usage)

    def worst_case_usd(self, input_tokens: int) -> float:
        """The most one request can cost."""
        return self.generation.worst_case_usd(input_tokens)

    def describe(self) -> str:
        """One line for logs."""
        return f"{self.model}, {self.mode}, prompt {self.prompt_sha256[:12]}"


def contacts_result(doc: PreparedDoc, fields: dict, settings: ContactsSettings,
                    empty: bool = False) -> dict:
    """A successful read, as ``store_wz_contacts`` takes it."""
    contacts = {"status": "ok", **fields, "content_hash": doc.content_hash,
                "model": settings.model, "prompt_sha256": settings.prompt_sha256,
                "mode": settings.mode}
    if empty:
        contacts["empty"] = True
    return {"website": doc.website, "content_hash": doc.content_hash,
            "outcome": "read", "contacts": contacts}


def contacts_failure(website: str, content_hash: str, message: str,
                     settings: ContactsSettings) -> dict:
    """A failed read; the store counts its attempt."""
    return {"website": website, "content_hash": content_hash, "outcome": "error",
            "contacts": {"status": "error", "error": clean_text(message)[:500],
                         "content_hash": content_hash, "model": settings.model,
                         "prompt_sha256": settings.prompt_sha256}}


def retarget(result: dict, doc: PreparedDoc) -> dict:
    """*result* for another site whose Impressum is the same."""
    contacts = {**result["contacts"], "content_hash": doc.content_hash}
    return {**result, "website": doc.website, "content_hash": doc.content_hash,
            "contacts": contacts}


def read_contacts_reply(doc: PreparedDoc, response, settings: ContactsSettings
                        ) -> tuple[dict, TokenUsage | None, float]:
    """Turn one contacts answer into a result, with its tokens and cost.

    An answer without the ``impressum`` object is a failed read whose error
    starts with ``unreadable answer`` (the batch path holds a job when many
    lines say that); it was billed, so its tokens count.
    """
    usage = usage_of(response)
    cost = settings.cost_usd(usage) if usage is not None else 0.0
    fields = parse_contacts(text_of(response))
    if fields is None:
        reason = finish_reason_of(response) or "?"
        return (contacts_failure(doc.website, doc.content_hash,
                                 f"unreadable answer (finish_reason {reason})",
                                 settings), usage, cost)
    return contacts_result(doc, fields, settings), usage, cost


def load_contacts_template() -> str:
    """``prompts/wz_contacts.txt`` as shipped."""
    from pathlib import Path

    from shared.paths import get_resource_path

    return Path(get_resource_path(CONTACTS_PROMPT_PATH)).read_text(encoding="utf-8")


class ContactsSource:
    """Turns websites into contacts requests, or into answers needing none."""

    def __init__(self, db, run_id: int, settings: ContactsSettings) -> None:
        """Bind the run."""
        self.db = db
        self.wz = WzStore(db)
        self.run_id = run_id
        self.settings = settings

    def prepare(self, websites: list[str]) -> tuple[list[PreparedDoc], list[dict]]:
        """Read the queue for *websites*.

        Returns:
            ``(docs, answered)``: requests to send (``input_sha256`` is the
            Impressum's, so identical ones can share one request), and
            results for sites without an Impressum, which need no call.
        """
        from enrichment.site_extractor.cache import from_json

        docs, answered = [], []
        for row in retry_busy(self.wz.get_wz_contacts_queue, websites,
                              self.run_id):
            crawled = from_json(row.get("compact_doc") or "")
            impressum = crawled.impressum if crawled is not None else ""
            doc = PreparedDoc(website=row["website"],
                              content_hash=row["content_hash"],
                              language=row.get("language") or "")
            prompt = build_contacts_prompt(self.settings.template, impressum)
            if prompt is None:
                answered.append(contacts_result(doc, nothing_found(),
                                                self.settings, empty=True))
                continue
            doc.prompt = prompt
            doc.input_sha256 = impressum_sha256(impressum)
            doc.input_tokens_max = len(prompt.encode("utf-8")) + PROMPT_OVERHEAD_TOKENS
            docs.append(doc)
        return docs, answered


@dataclass
class ContactsSummary:
    """What a contacts stage did.

    Attributes:
        run_id: The run.
        read: Successful reads stored (copies for identical Impressums
            included, empty ones not).
        empty: Sites without an Impressum, answered without a call.
        errors: Failed reads stored.
        reused: Sites answered with the read of an identical Impressum.
        deferred: Requests the server failed (5xx); they stay queued.
        calls: Requests answered.
        prompt_tokens: Input tokens of those answers.
        output_tokens: Output tokens (thinking included).
        cost_usd: What they cost.
        status: ``completed``, ``stopped``, ``quota_exhausted``, ``failed``.
        reason: Why it stopped early, if it did.
        seconds: Wall time.
    """

    run_id: int
    read: int = 0
    empty: int = 0
    errors: int = 0
    reused: int = 0
    deferred: int = 0
    calls: int = 0
    prompt_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float = 0.0
    status: str = "completed"
    reason: str = ""
    seconds: float = 0.0
    _usage: dict = field(default_factory=dict, repr=False)

    def add(self, usage: TokenUsage | None, cost: float) -> None:
        """Count one answered request."""
        self.calls += 1
        self.cost_usd += cost
        prompt = usage.prompt if usage else 0
        output = (usage.output + usage.thinking) if usage else 0
        self.prompt_tokens += prompt
        self.output_tokens += output
        for column, value in (("contacts_prompt_tokens", prompt),
                              ("contacts_output_tokens", output),
                              ("contacts_cost_usd", cost)):
            self._usage[column] = self._usage.get(column, 0) + value

    def take_usage(self) -> dict:
        """The usage not yet added to the run, and forget it."""
        usage, self._usage = self._usage, {}
        return usage


#: Bytes a condensed Impressum takes at most (2,000 characters of German).
MAX_IMPRESSUM_BYTES = 4_000


def contacts_estimate(db, run: dict | None, ok_sites: list[str], documents: int,
                      settings: ContactsSettings) -> dict:
    """What the contacts stage would read and cost after classifying. Read-only.

    Args:
        db: The manager.
        run: The run, if it exists.
        ok_sites: Crawled sites of the sample.
        documents: Documents the classify stage would still judge.
        settings: The contacts settings.

    Returns:
        ``calls`` (an upper bound: sites without an Impressum need none),
        ``per_call_usd``, ``expected_usd``, ``worst_usd`` and ``source``.
    """
    wz = WzStore(db)
    pending = 0
    if run is not None:
        for chunk in chunked(ok_sites, QUEUE_CHUNK):
            pending += len(wz.get_wz_contacts_queue_websites(chunk, run["id"]))
    calls = pending + documents
    worst_input = (len(settings.template.encode("utf-8")) + MAX_IMPRESSUM_BYTES
                   + PROMPT_OVERHEAD_TOKENS)
    return {"calls": calls, "pending": pending, "per_call_usd": settings.expected_usd,
            "expected_usd": calls * settings.expected_usd,
            "worst_usd": calls * settings.worst_case_usd(worst_input),
            "source": (f"{settings.model} {settings.mode} at the tokens measured on "
                       f"474 sites (2026-10-11)"),
            "settings": settings}


def format_contacts_estimate(figures: dict) -> str:
    """The contacts lines of ``estimate``."""
    return (f"contacts       {figures['calls']:,} reads at most "
            f"({figures['pending']:,} "
            f"of sites already classified) with {figures['settings'].describe()}\n"
            f"contacts cost  ${figures['expected_usd']:.2f} expected "
            f"(${figures['per_call_usd']:.6f} per read: {figures['source']}), "
            f"worst case ${figures['worst_usd']:.2f}")


def contacts_report_lines(results: list[dict], run: dict) -> list[str]:
    """The contacts section of a run report; empty when it read none."""
    rows = [row["contacts"] for row in results
            if row.get("contacts") and row["outcome"] in ("coded", "refused")]
    if not rows:
        return []
    from enrichment.result_mapping import impressum_to_result
    from enrichment.wz_classifier.contacts import CONTACT_CONFIDENCE_THRESHOLD

    ok = [c for c in rows if c.get("status") == "ok"]
    accepted = [impressum_to_result(c, CONTACT_CONFIDENCE_THRESHOLD)[1] for c in ok]
    empty = sum(1 for c in ok if c.get("empty"))
    versions = sorted({(c.get("model", "?"), str(c.get("prompt_sha256", "?"))[:12])
                       for c in rows})
    lines = ["", "contacts (Impressum, separate call)",
             f"  read {len(ok):,} (no Impressum {empty:,}),"
             f" failed {len(rows) - len(ok):,}; CEO accepted "
             f"{sum(f['ceo_found'] for f in accepted):,}, e-mail "
             f"{sum(f['email_found'] for f in accepted):,}",
             f"  cost ${run.get('contacts_cost_usd', 0):.4f}: prompt "
             f"{run.get('contacts_prompt_tokens', 0):,} / output "
             f"{run.get('contacts_output_tokens', 0):,} tokens"]
    lines += [f"  {model}, prompt {sha}" for model, sha in versions]
    if len(versions) > 1:
        lines.append("  WARNING: contacts read with more than one model or prompt")
    return lines


def format_contacts_stage(summary: ContactsSummary) -> str:
    """One block for the command line."""
    tail = f" - {summary.status.upper()}: {summary.reason}" if summary.reason else ""
    return (f"contacts  run {summary.run_id}: read {summary.read:,} (identical "
            f"Impressum reused {summary.reused:,}), no Impressum {summary.empty:,}, "
            f"failed {summary.errors:,}, deferred {summary.deferred:,}; "
            f"{summary.calls:,} calls, {summary.prompt_tokens:,} prompt / "
            f"{summary.output_tokens:,} output tokens, ${summary.cost_usd:.4f}"
            f"{tail}")


class InteractiveContacts:
    """Reads a run's contacts with a bounded pool of ``generate_content`` calls.

    Every database call happens on the thread that calls :meth:`run`.
    """

    def __init__(self, db, run_id: int, settings: ContactsSettings, client, *,
                 budget_usd: float | None, workers: int = 4,
                 stop_event: threading.Event | None = None,
                 policy: RetryPolicy | None = None) -> None:
        """Bind the run.

        Args:
            db: A connected manager.
            run_id: The run.
            settings: The contacts settings (interactive mode).
            client: Gemini client.
            budget_usd: Spend cap of this stage.
            workers: Calls in flight, capped at ``MAX_WORKERS``.
            stop_event: Set to stop gracefully.
            policy: Backoff for retryable failures.
        """
        self.db = db
        self.wz = WzStore(db)
        self.settings = settings
        self.client = client
        self.workers = max(1, min(int(workers), MAX_WORKERS))
        self.stop_event = stop_event or threading.Event()
        self.policy = policy or RetryPolicy()
        self.ledger = Ledger(budget_usd)
        self.source = ContactsSource(db, run_id, settings)
        self.summary = ContactsSummary(run_id=run_id)
        self.pending: list[dict] = []
        #: Successful reads by Impressum sha256, for later identical ones.
        self.produced: dict[str, dict] = {}
        self.failures_in_a_row = 0
        self.busy_in_a_row = 0

    def run(self, websites: list[str]) -> ContactsSummary:
        """Read the contacts of *websites* that still need them, once."""
        started = time.monotonic()
        pool = ThreadPoolExecutor(max_workers=self.workers,
                                  thread_name_prefix="wz-contacts")
        in_flight: dict[Future, tuple[PreparedDoc, float]] = {}
        waiting: dict[str, list[PreparedDoc]] = {}
        try:
            for chunk in chunked(list(websites), QUEUE_CHUNK):
                if self._stopped():
                    break
                docs, answered = self.source.prepare(chunk)
                for result in answered:
                    self._record(result, empty=True)
                self._send(pool, deque(docs), in_flight, waiting)
            self._drain(in_flight, waiting, block=True)
        finally:
            pool.shutdown(wait=True, cancel_futures=True)
            self._flush(force=True)
            self.summary.seconds = time.monotonic() - started
        return self.summary

    def _stopped(self) -> bool:
        if self.stop_event.is_set() and self.summary.status == "completed":
            self._halt("stopped", "interrupted")
        return self.summary.status != "completed"

    def _halt(self, status: str, reason: str) -> None:
        if self.summary.status == "completed":
            self.summary.status, self.summary.reason = status, reason
            logger.warning("contacts stage stops: %s", reason)

    def _send(self, pool, ready: deque, in_flight: dict, waiting: dict) -> None:
        """Submit what fits; wait for answers while the pool is full."""
        while ready and not self._stopped():
            doc = ready[0]
            if doc.input_sha256 in self.produced:
                ready.popleft()
                self._record(retarget(self.produced[doc.input_sha256], doc),
                             reused=True)
                continue
            if doc.input_sha256 in waiting:
                waiting[doc.input_sha256].append(ready.popleft())
                continue
            if len(in_flight) >= self.workers:
                self._drain(in_flight, waiting, block=False)
                continue
            reserve = self.settings.worst_case_usd(doc.input_tokens_max)
            if not self.ledger.affordable(reserve):
                self._halt("stopped", f"budget ${self.ledger.budget_usd:.2f} reached")
                break
            ready.popleft()
            self.ledger.reserve(reserve)
            waiting[doc.input_sha256] = []
            future = pool.submit(call_judge, self.client, self.settings, doc,
                                 self.policy, self.stop_event)
            in_flight[future] = (doc, reserve)

    def _drain(self, in_flight: dict, waiting: dict, block: bool) -> None:
        """Book finished calls: all of them when *block*, else at least one."""
        while in_flight:
            done, _ = wait(list(in_flight), timeout=0.5, return_when=FIRST_COMPLETED)
            for future in done:
                doc, reserve = in_flight.pop(future)
                self.ledger.release(reserve)
                self._complete(doc, reserve, future.result(),
                               waiting.pop(doc.input_sha256, []))
            self._flush()
            if done and not block:
                return

    def _complete(self, doc: PreparedDoc, reserve: float, call, copies: list) -> None:
        """Book one call and the identical Impressums that waited for it."""
        if call.response is not None:
            result, usage, cost = read_contacts_reply(doc, call.response,
                                                      self.settings)
            self._spend(usage, cost, reserve)
            self._record(result)
            ok = result["outcome"] == "read"
            if ok:
                self.produced[doc.input_sha256] = result
            for other in copies:
                self._record(retarget(result, other), reused=ok)
            self.failures_in_a_row = 0 if ok else self.failures_in_a_row + 1
            self.busy_in_a_row = 0
        else:
            self._failed(doc, reserve, call, copies)
        if self.failures_in_a_row >= MAX_CONSECUTIVE_FAILURES:
            self._halt("stopped", f"{self.failures_in_a_row} failed reads in a row")

    def _spend(self, usage: TokenUsage | None, cost: float, reserve: float) -> None:
        if usage is None:
            self.ledger.spend_uncertain(reserve)
        else:
            self.ledger.spend(cost)
        self.summary.add(usage, cost)

    def _failed(self, doc: PreparedDoc, reserve: float, call, copies: list) -> None:
        """A call without an answer: halt, defer, or record a failed read."""
        error = f"{type(call.error).__name__}: {call.error}"
        if call.kind == INTERRUPTED:
            return
        if call.kind == RATE_LIMITED:
            self._halt("quota_exhausted", f"rate limited: {error}")
        elif call.kind in (FATAL, NOT_SENT):
            self._halt("failed", f"the API refused or was unreachable: {error}")
        elif call.kind == SERVER_BUSY:
            self.summary.deferred += 1 + len(copies)
            self.busy_in_a_row += 1
            if self.busy_in_a_row >= MAX_BUSY_IN_A_ROW:
                self._halt("stopped", f"5xx {self.busy_in_a_row} times in a row")
        else:
            if billed_on_failure(call.error):
                self.ledger.spend_uncertain(reserve)
            for target in (doc, *copies):
                self._record(contacts_failure(target.website, target.content_hash,
                                              error, self.settings))
            self.failures_in_a_row += 1

    def _record(self, result: dict, empty: bool = False, reused: bool = False) -> None:
        self.pending.append(result)
        if result["outcome"] == "error":
            self.summary.errors += 1
        elif empty:
            self.summary.empty += 1
        else:
            self.summary.read += 1
            self.summary.reused += reused

    def _flush(self, force: bool = False) -> None:
        """Store pending results in batches, then add their usage to the run."""
        while self.pending and (force or len(self.pending) >= STORE_BATCH):
            batch, self.pending = self.pending[:STORE_BATCH], self.pending[STORE_BATCH:]
            retry_busy(self.wz.store_wz_contacts, self.summary.run_id, batch)
        usage = self.summary.take_usage() if not self.pending else {}
        if any(usage.values()):
            retry_busy(self.wz.add_wz_run_usage, self.summary.run_id, usage)
