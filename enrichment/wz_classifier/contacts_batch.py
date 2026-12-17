#!/usr/bin/env python3
"""The contacts stage through the Gemini Batch API.

A batch job runs exactly one model, so contacts requests travel in jobs of
their own (``wz_batch_jobs.task = 'contacts'``, the contacts model, the
prompt's sha256), next to and independent of the run's WZ judge jobs. They
reuse the WZ batch machinery: the same request renderer and JSONL lines, the
same submission of groups under one budget and the key's enqueued-token cap
(counted per model), the same saved results file, held jobs, orphan recovery,
cancel / abandon / recollect, and ``--until-done`` rounds.

What differs is only what a line is turned into: a contacts read stored in
``wz_site_results.contacts`` by ``store_wz_contacts_batch_results`` (which
claims each request once), never a verdict, an attempt or a run status.
"""
from __future__ import annotations

import logging
import threading
from pathlib import Path

from database.wz import WzStore
from enrichment.wz_classifier.batch import (
    QUEUE_CHUNK,
    STORE_BATCH,
    Halt,
    Ledger,
    PreparedDoc,
    RetryPolicy,
    chunked,
    enqueue_tokens,
    retry_busy,
)
from enrichment.wz_classifier.batch_jobs import (
    ENQUEUED_HEADROOM,
    MAX_SERVER_RELEASES,
    MAX_UNREADABLE_SHARE,
    MIN_HELD_LINES,
    NOT_QUEUED,
    RELEASE_STATES,
    RESULT_STATES,
    PlannedLine,
    PollSummary,
    RequestRenderer,
    SubmitSummary,
    UntilDoneSummary,
    _fit,
    _line_error,
    _rounds,
    _settle_ledger,
    _submit_groups,
    enqueued_tokens,
    in_flight_jobs,
    parse_rest_response,
    parse_result_lines,
    refresh_states,
    request_key,
)
from enrichment.wz_classifier.contacts_stage import (
    ContactsSettings,
    ContactsSource,
    contacts_failure,
    read_contacts_reply,
    retarget,
)

logger = logging.getLogger(__name__)


# =========================================================================
# Submitting
# =========================================================================

def reserve_contacts_jobs(db, run_id: int, ledger: Ledger) -> dict[int, float]:
    """Hold the worst case of the run's open contacts jobs against *ledger*."""
    wz = WzStore(db)
    own = {job["id"]: float(job["worst_case_usd"])
           for job in wz.get_wz_batch_jobs(run_id=run_id, unresolved_only=True,
                                           task="contacts")}
    for worst in own.values():
        ledger.reserve(worst)
    return own


def _plan_contacts(db, run_id: int, settings: ContactsSettings, queue: list[str],
                   summary: SubmitSummary, room: int | None,
                   stop_event: threading.Event) -> tuple[list[PlannedLine], list[str]]:
    """Prepare the queue into lines; one line per distinct Impressum.

    Sites without an Impressum are answered and stored at once.

    Returns:
        ``(lines, unprepared)``: the planned lines, and the websites left
        unprepared because the queue's room is spent or the stop was asked.
    """
    wz = WzStore(db)
    source = ContactsSource(db, run_id, settings)
    lines: dict[str, PlannedLine] = {}
    used_keys: set[str] = set()
    planned_tokens = 0
    for position, chunk in enumerate(chunked(queue, QUEUE_CHUNK)):
        if stop_event.is_set() or (room is not None and lines
                                   and planned_tokens >= room):
            if stop_event.is_set():
                summary.halt = Halt("stopped", "interrupted")
            return list(lines.values()), queue[position * QUEUE_CHUNK:]
        docs, answered = source.prepare(chunk)
        for batch in chunked(answered, STORE_BATCH):
            retry_busy(wz.store_wz_contacts, run_id, batch)
        summary.answered += len(answered)
        for doc in docs:
            planned_tokens += _add_line(lines, used_keys, doc, settings)
    return list(lines.values()), []


def _add_line(lines: dict[str, PlannedLine], used_keys: set[str],
              doc: PreparedDoc, settings: ContactsSettings) -> int:
    """Add *doc* to its Impressum's line; returns the tokens a new line adds."""
    if doc.input_sha256 in lines:
        doc.prompt = ""
        lines[doc.input_sha256].duplicates.append(doc)
        return 0
    key = request_key(doc.website, used_keys)
    used_keys.add(key)
    tokens = enqueue_tokens(len(doc.prompt.encode("utf-8")))
    lines[doc.input_sha256] = PlannedLine(
        key=key, primary=doc,
        worst_case_usd=settings.worst_case_usd(doc.input_tokens_max),
        expected_usd=settings.expected_usd, tokens=tokens)
    return tokens


def submit_contacts(db, run_id: int, settings: ContactsSettings, client,
                    websites: list[str], *, budget_usd: float | None,
                    job_size: int, max_enqueued_tokens: int | None,
                    stop_event: threading.Event | None = None,
                    policy: RetryPolicy | None = None, host: str | None = None,
                    ledger: Ledger | None = None) -> SubmitSummary:
    """Submit contacts jobs for the sites that still need a read.

    Websites with an open contacts request are skipped; WZ requests in
    flight do not matter. Nothing is noted on the run and its status is
    never touched.

    Args:
        db: The manager.
        run_id: The run.
        settings: Contacts settings, batch mode.
        client: Gemini client.
        websites: The sample.
        budget_usd: Spend cap (when *ledger* is None).
        job_size: Lines per job.
        max_enqueued_tokens: The key's enqueued-token limit for the contacts
            model, or None.
        stop_event: Set to stop before the next job.
        policy: Backoff for transient upload failures.
        host: This PC.
        ledger: A ledger shared across rounds.

    Returns:
        What was submitted; ``waiting`` counts sites left for a later round.
    """
    wz = WzStore(db)
    stop_event = stop_event or threading.Event()
    summary = SubmitSummary(run_id=run_id)
    if ledger is None:
        ledger = Ledger(budget_usd)
        summary.open_reserved_usd = sum(reserve_contacts_jobs(db, run_id,
                                                              ledger).values())
    room = _queue_room(db, client, settings.model, max_enqueued_tokens, summary)
    open_sites = wz.get_wz_open_batch_websites(run_id, task="contacts")
    queue = [w for w in websites if w not in open_sites]
    planned, unprepared = _plan_contacts(db, run_id, settings, queue, summary,
                                         room, stop_event)
    _submit_planned(db, client, run_id, settings, planned, summary, ledger,
                    budget_usd=budget_usd, job_size=job_size, room=room,
                    host=host, policy=policy, stop_event=stop_event)
    if unprepared:
        summary.waiting += len(retry_busy(wz.get_wz_contacts_queue_websites,
                                          unprepared, run_id))
    return summary


def _queue_room(db, client, model: str, max_enqueued_tokens: int | None,
                summary: SubmitSummary) -> int | None:
    """Tokens the key's batch queue still holds for *model*; None without a cap."""
    if max_enqueued_tokens is None:
        return None
    refresh_states(db, client, in_flight_jobs(db, model))
    summary.enqueued_tokens = enqueued_tokens(db, model)
    summary.cap_tokens = int(max_enqueued_tokens * ENQUEUED_HEADROOM)
    return summary.cap_tokens - summary.enqueued_tokens


def _submit_planned(db, client, run_id: int, settings: ContactsSettings,
                    planned: list[PlannedLine], summary: SubmitSummary,
                    ledger: Ledger, *, budget_usd: float | None, job_size: int,
                    room: int | None, host: str | None,
                    policy: RetryPolicy | None,
                    stop_event: threading.Event) -> None:
    """Fit the planned lines into the queue's room and submit them as jobs."""
    summary.lines = len(planned)
    summary.websites = sum(line.websites for line in planned)
    taken = _fit(planned, room, nothing_in_flight=summary.enqueued_tokens == 0)
    waiting = planned[len(taken):]
    groups = list(chunked(taken, max(1, job_size)))
    renderer = RequestRenderer() if groups else None
    try:
        done = _submit_groups(db, client, run_id, settings, groups, renderer,
                              ledger, summary, budget_usd=budget_usd, host=host,
                              policy=policy, stop_event=stop_event,
                              task="contacts",
                              prompt_sha256=settings.prompt_sha256)
    finally:
        if renderer is not None:
            renderer.close()
    for group in groups[done:]:
        waiting.extend(group)
    summary.waiting_lines = len(waiting)
    summary.waiting = sum(line.websites for line in waiting)


# =========================================================================
# Collecting
# =========================================================================

def _primary(rows: list[dict]) -> dict:
    return next((row for row in rows if row["is_primary"]), rows[0])


def _doc(row: dict) -> PreparedDoc:
    return PreparedDoc(website=row["website"], content_hash=row["content_hash"],
                       language=row.get("language") or "")


def read_contacts_line(rows: list[dict], line: dict, settings: ContactsSettings
                       ) -> tuple[dict | None, object, float, bool]:
    """Read one result line for its key's primary website.

    Returns:
        ``(result, usage, cost, readable)``: the contacts result (None for a
        line that failed with a 5xx, which goes back unattempted), its
        tokens and cost, and whether the line could be read at all (an
        answer cut at MAX_TOKENS counts as readable, as for verdicts).
    """
    primary = _primary(rows)
    error, response = line.get("error"), line.get("response")
    if not error and response:
        try:
            parsed = parse_rest_response(response)
        except Exception as exc:  # noqa: BLE001 - one bad line, not a crash
            return (contacts_failure(primary["website"], primary["content_hash"],
                                     f"unreadable batch response: {exc}",
                                     settings), None, 0.0, False)
        result, usage, cost = read_contacts_reply(_doc(primary), parsed, settings)
        unreadable = (result["outcome"] == "error"
                      and "finish_reason MAX_TOKENS" not in
                      result["contacts"].get("error", ""))
        return result, usage, cost, not unreadable
    code = error.get("code") if isinstance(error, dict) else None
    if isinstance(code, int) and code >= 500:
        return None, None, 0.0, True
    message = _line_error(error) if error else "batch line without a response"
    return (contacts_failure(primary["website"], primary["content_hash"], message,
                             settings), None, 0.0, True)


def _items(rows: list[dict], result: dict | None, usage, cost: float) -> list[dict]:
    """Store items for a key's open rows.

    The line's spend goes with the primary website's item only, so a poll
    resuming after a crash (primary claimed, duplicates still open) counts
    nothing twice.
    """
    open_rows = [row for row in rows if row["resolved_at"] is None]
    if result is None:
        return [{"website": row["website"], "outcome": "released", "result": None,
                 "server_error": True} for row in open_rows]
    items = []
    for row in open_rows:
        own = (result if row["website"] == result["website"] else
               retarget(result, _doc(row)) if result["outcome"] == "read" else
               {**result, "website": row["website"],
                "content_hash": row["content_hash"],
                "contacts": {**result["contacts"],
                             "content_hash": row["content_hash"]}})
        item = {"website": row["website"], "outcome": own["outcome"], "result": own}
        if row["is_primary"]:
            item["usage"] = {
                "contacts_prompt_tokens": usage.prompt if usage else 0,
                "contacts_output_tokens": ((usage.output + usage.thinking)
                                           if usage else 0),
                "contacts_cost_usd": cost}
        items.append(item)
    return items


def _give_up_on_server_failures(db, run_id: int, rows_by_key: dict, outcomes: dict,
                                settings: ContactsSettings) -> None:
    """A 5xx line becomes a failed read once its site came back too often."""
    wz = WzStore(db)
    failing = {key: _primary(rows_by_key[key])
               for key, outcome in outcomes.items() if outcome[0] is None}
    if not failing:
        return
    counts = retry_busy(wz.count_wz_server_releases, run_id,
                        [row["website"] for row in failing.values()],
                        task="contacts")
    for key, primary in failing.items():
        times = counts.get(primary["website"], 0) + 1
        if times >= MAX_SERVER_RELEASES:
            outcomes[key] = (contacts_failure(
                primary["website"], primary["content_hash"],
                f"the server failed this read {times} times", settings),
                None, 0.0, True)


def collect_contacts(db, job: dict, settings: ContactsSettings, state: str,
                     payload: bytes | str, summary: PollSummary,
                     force: bool = False) -> bool:
    """Store every open request of a contacts job that has a result line.

    The hold rule is the verdicts': more than :data:`MAX_UNREADABLE_SHARE` of
    the lines, and at least :data:`MIN_HELD_LINES`, unreadable or (for a
    succeeded job) missing holds the job for ``batch recollect``.

    Returns:
        False when the job is held, True otherwise.
    """
    wz = WzStore(db)
    parsed = parse_result_lines(payload)
    rows_by_key: dict[str, list[dict]] = {}
    for row in wz.get_wz_batch_requests(job["id"], unresolved_only=False):
        rows_by_key.setdefault(row["request_key"], []).append(row)
    outcomes = {key: read_contacts_line(rows_by_key[key], line, settings)
                for key, line in parsed.lines.items() if key in rows_by_key}
    unreadable = (len(parsed.unreadable) + len(set(parsed.lines) - set(rows_by_key))
                  + sum(1 for outcome in outcomes.values() if not outcome[3]))
    missing = (len(set(rows_by_key) - set(parsed.lines))
               if state in RESULT_STATES else 0)
    total = max(len(rows_by_key), len(parsed.lines) + len(parsed.unreadable), 1)
    if ((unreadable + missing) / total > MAX_UNREADABLE_SHARE
            and unreadable + missing >= MIN_HELD_LINES and not force):
        message = (f"held: {unreadable} unreadable and {missing} missing of {total} "
                   f"contacts lines; 'batch recollect {job['id']}' after a look "
                   f"(--force to store anyway)")
        retry_busy(wz.update_wz_batch_job, job["id"], {"error": message})
        summary.held += 1
        summary.messages.append(f"job {job['id']} {message}")
        return False
    _give_up_on_server_failures(db, job["run_id"], rows_by_key, outcomes, settings)
    items = []
    for key, rows in rows_by_key.items():
        if key in outcomes:
            result, usage, cost, _ = outcomes[key]
            items.extend(_items(rows, result, usage, cost))
    _store_contacts_items(db, job, items, summary)
    return True


def _store_contacts_items(db, job: dict, items: list[dict],
                          summary: PollSummary) -> None:
    """Store in batches; count only what this call claimed."""
    wz = WzStore(db)
    for batch in chunked(items, STORE_BATCH):
        claimed = retry_busy(wz.store_wz_contacts_batch_results, job["id"],
                             job["run_id"], batch)
        for item in batch:
            if item["website"] not in claimed:
                continue
            summary.cost_usd += float((item.get("usage") or {}).get(
                "contacts_cost_usd", 0.0))
            if item["outcome"] == "read":
                summary.contacts_read += 1
            elif item["outcome"] == "error":
                summary.contacts_failed += 1
            else:
                summary.released += 1
                summary.server_released += bool(item.get("server_error"))


def settle_contacts_job(db, job: dict, state: str, payload: bytes | str | None,
                        summary: PollSummary, force: bool = False) -> bool:
    """Collect a finished contacts job and give its other requests an outcome.

    A cancelled job's open requests go back unattempted; those missing from
    the results or of a failed job become failed reads (an attempt of the
    contacts stage, never of the WZ verdict).

    Returns:
        Whether the job is resolved now; False while it is held.
    """
    wz = WzStore(db)
    settings = ContactsSettings.for_job(job)
    if payload is not None and not collect_contacts(db, job, settings, state,
                                                    payload, summary, force=force):
        return False
    open_rows = wz.get_wz_batch_requests(job["id"], unresolved_only=True)
    if open_rows:
        if state in RELEASE_STATES:
            items = [{"website": row["website"], "outcome": "released",
                      "result": None} for row in open_rows]
        else:
            reason = ("missing from the batch results" if state in RESULT_STATES
                      else f"batch job {state}")
            items = [{"website": row["website"], "outcome": "error",
                      "result": contacts_failure(row["website"], row["content_hash"],
                                                 reason, settings)}
                     for row in open_rows]
        _store_contacts_items(db, job, items, summary)
    if retry_busy(wz.resolve_wz_batch_job, job["id"]):
        summary.resolved += 1
        return True
    return False


# =========================================================================
# Rounds
# =========================================================================

def contacts_until_done(db, run_id: int, settings: ContactsSettings, client,
                        websites: list[str], *, budget_usd: float | None,
                        job_size: int, max_enqueued_tokens: int | None,
                        interval: float, stop_event: threading.Event | None = None,
                        policy: RetryPolicy | None = None, host: str | None = None,
                        results_dir: str | Path | None = None) -> UntilDoneSummary:
    """Submit contacts rounds and collect them until no site waits.

    The WZ loop's rounds (:func:`batch_jobs._rounds`) with a contacts
    submission: one budget across rounds, the queue cap of the contacts
    model, backoff after a quota refusal, a stop after rounds of nothing but
    5xx. The run's status is never set here; a poll may still finish the run
    when it collects the run's last WZ job.
    """
    stop_event = stop_event or threading.Event()
    ledger = Ledger(budget_usd)
    own = reserve_contacts_jobs(db, run_id, ledger)
    summary = UntilDoneSummary(run_id=run_id, open_reserved_usd=sum(own.values()))

    def submit(cap: int | None) -> SubmitSummary:
        return submit_contacts(db, run_id, settings, client, websites,
                               budget_usd=budget_usd, job_size=job_size,
                               max_enqueued_tokens=cap, stop_event=stop_event,
                               policy=policy, host=host, ledger=ledger)

    try:
        final = _rounds(db, run_id, settings, None, client, None, websites,
                        budget_usd=budget_usd, job_size=job_size,
                        cap=max_enqueued_tokens, interval=interval,
                        stop_event=stop_event, policy=policy, host=host,
                        results_dir=results_dir, renderer=None, ledger=ledger,
                        own=own, summary=summary, submit=submit, task="contacts",
                        hold_run=False)
    finally:
        _settle_ledger(db, run_id, ledger, own)
        summary.spent_usd = ledger.spent_usd
        summary.reserved_usd = ledger.reserved_usd
    summary.status = final or "running"
    return summary


def contacts_jobs_submitted(summary: SubmitSummary) -> int:
    """Jobs a submission put in Google's queue."""
    return sum(1 for job in summary.jobs if job.state not in NOT_QUEUED)
