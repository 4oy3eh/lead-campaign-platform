#!/usr/bin/env python3
"""Night-batch enrichment via the Gemini Batch API (50 % token discount).

Two-phase flow, designed to survive app restarts (state on disk):

  Phase 1 — SUBMIT (evening), :class:`BatchSubmitWorker`:
    1. Query companies (same filters as the unified enricher).
    2. Scrape homepages in parallel (HTTP only — free), resolve impressum /
       contact URLs heuristically, fetch those pages too when found.
    3. Stream 1–2 requests per company into CHUNKED JSONL files
       (company-atomic; default 150 requests / 4 MB per chunk — keeps each
       job under the Batch API enqueued-tokens quota):
         hp-…  homepage_analyzer        → industry (+ URLs when heuristic missed)
         ic-…  impressum_contact_analyzer → CEO/email/address + form structure
    4. Save the session FIRST, then upload each chunk and create one batch
       job per chunk. A 429 (batch enqueued-tokens quota) is not fatal:
       remaining chunks stay "pending" in the session and are submitted by
       the next Collect run when quota frees up — the scrape is never lost.

  Phase 2 — COLLECT (morning), :class:`BatchCollectWorker`:
    1. Load the latest open session; submit any still-pending chunks first.
    2. Poll all jobs once. Results are applied only when EVERY job of the
       current round finished — then industry/CEO/email/address and contact
       forms are written to the DB and redirect duplicates propagated.
    3. Companies whose impressum/contact URLs were only discovered by Gemini
       in round 1 get their pages scraped now and a small ROUND-2 batch job is
       submitted automatically; collect again later to finish them.

Batch jobs are billed at 50 % of interactive token prices and have a 24 h
completion target (usually much faster). Jobs are created with the first
Gemini entry of the AI list; batch jobs and files belong to the key's
project, so every job stores the fingerprint of its key (``key_fp``) and is
collected with that entry, wherever it stands in the list by then.

``batches.create`` is sent once and never retried: a 4xx answer means nothing
was created (the chunk stays pending), a 5xx or a transport failure leaves
the outcome unknown. Such a chunk is parked in ``session["create_unknown"]``
under its unique display name; the next Collect looks the job up
(``find_batch_job``) and only submits the chunk again when the job provably
does not exist.
"""
from __future__ import annotations

import json
import logging
import re
import secrets
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Optional, TextIO

from PyQt6.QtCore import QThread, pyqtSignal

from enrichment.page_distill import (
    condense_impressum_text,
    extract_form_essentials,
    extract_homepage_essentials,
    find_links_heuristic,
)
from enrichment.company_name import (
    decide_company_name,
    parse_name_candidate,
    website_variants,
)
from enrichment.result_mapping import (
    form_to_payload,
    impressum_to_result,
    parse_json,
)
from shared.concurrency import iter_completed_windowed
from shared.i18n import tr
from shared.i18n_keys import K
from shared.llm.errors import RETRY_SAME_KINDS, ErrorKind, LLMError
from shared.llm.failover import key_fingerprint
from shared.llm.gemini import batch_client, classify_gemini, find_batch_job, refused_by_server
from shared.llm.pii import Policy, ensure_ready, has_exact_placeholder, redact
from shared.org_key import same_site
from workers.unified_enrichment_worker import (
    UnifiedEnrichmentConfig,
    _RedirectCache,
)

logger = logging.getLogger(__name__)

#: `_BatchWorkerBase._poll_job` after a rate limit: look the job up later.
LOOKUP_LATER = "lookup_later"
#: Answers to ``batches.get`` that mean "this key's project does not have the job".
_NOT_THIS_PROJECT = frozenset({ErrorKind.AUTH, ErrorKind.MODEL})


SESSIONS_SUBDIR = "data/batch_sessions"

# Job states that mean "results are available" (PARTIALLY_SUCCEEDED still
# carries per-request results for the successful part).
_DONE_STATES = ("JOB_STATE_SUCCEEDED", "JOB_STATE_PARTIALLY_SUCCEEDED")
_FAILED_STATES = ("JOB_STATE_FAILED", "JOB_STATE_CANCELLED", "JOB_STATE_EXPIRED")


# ---------------------------------------------------------------------------
# Pure helpers (no I/O — unit-testable)
# ---------------------------------------------------------------------------

# Characters that JSON allows RAW inside strings but that split a JSONL line:
# U+0085 NEL, U+2028 LINE SEPARATOR, U+2029 PARAGRAPH SEPARATOR. json.dumps
# escapes \n and \r to \\n / \\r, so those never split a line and are excluded.
_JSONL_LINEBREAKS = re.compile("[\x85\u2028\u2029]")


def _is_transient_server_error(exc: Exception) -> bool:
    """True for retryable Batch API blips: a 5xx answer or a connect error.

    Read from the error type and status code (``classify_gemini``), never
    from the message text.
    """
    error = classify_gemini(exc)
    return error is not None and error.kind in RETRY_SAME_KINDS


def api_call_with_retry(
    fn,
    *args,
    label: str = "api",
    is_running=lambda: True,
    log=lambda _m: None,
    delays: tuple = (5, 15, 30, 60),
    **kwargs,
):
    """Call *fn*, retrying transient server errors with fixed backoff.

    503 UNAVAILABLE / 500 INTERNAL are frequent brief blips on the batch
    endpoints; without retry a single one crashed the whole Collect pass.
    Client errors (429 etc.) are NOT retried — callers handle quota explicitly.
    Never use it for ``batches.create``: a create that failed with a 5xx may
    have created the job, and a retry would pay for it twice.

    Args:
        fn: Callable to invoke.
        *args, **kwargs: Forwarded to *fn*.
        label: Short name for log lines.
        is_running: Returns False to abort waits/retries (worker stop).
        log: One-arg logging callback.
        delays: Backoff schedule in seconds; len(delays) retries after the
            first attempt.

    Returns:
        The call result.

    Raises:
        The last exception when retries are exhausted, the error is not a
        transient server error, or *is_running* turns False.
    """
    for attempt, delay in enumerate((*delays, None)):
        try:
            return fn(*args, **kwargs)
        except Exception as exc:
            if delay is None or not is_running() or not _is_transient_server_error(exc):
                raise
            log(
                f"⚠ {label}: transient server error ({str(exc)[:60]}…) — "
                f"retry {attempt + 1}/{len(delays)} in {delay}s"
            )
            end = time.monotonic() + delay
            while is_running() and time.monotonic() < end:
                time.sleep(min(1.0, end - time.monotonic()))
            if not is_running():
                # Stop during the wait: no further attempt.
                raise


def build_jsonl_line(key: str, prompt: str, schema: Optional[dict] = None) -> str:
    """Serialise one Batch API request as a JSONL line.

    Args:
        key: Unique request key (echoed back in the result line).
        prompt: Full prompt text.
        schema: Optional response_schema dict (constrained decoding — e.g.
            the industry enum for homepage requests).

    Returns:
        Single-line JSON string (no trailing newline).
    """
    generation_config: dict = {
        "response_mime_type": "application/json",
        "temperature": 0.0,
    }
    if schema is not None:
        generation_config["response_schema"] = schema
    line = json.dumps(
        {
            "key": key,
            "request": {
                "contents": [{"parts": [{"text": prompt}], "role": "user"}],
                "generation_config": generation_config,
            },
        },
        ensure_ascii=False,
    )
    # json.dumps(ensure_ascii=False) leaves Unicode line separators RAW inside
    # string values (U+2028/U+2029/U+0085 and bare CR). They are legal JSON but
    # break JSONL: each is a physical line break, so one request splits across
    # lines and the Batch API rejects the file with "unexpected newline" (400).
    # Such chars occur in scraped German web text (pasted from Word/PDF).
    return _JSONL_LINEBREAKS.sub(" ", line)


def parse_result_line(line: str) -> tuple[str, Optional[dict], Optional[str]]:
    """Parse one line of the batch result JSONL.

    Args:
        line: Raw JSONL line from the results file.

    Returns:
        Tuple ``(key, parsed_json_or_None, error_message_or_None)``.
        ``parsed_json`` is the model's JSON output (already dict-parsed);
        ``error`` is set when the request failed or the output was unusable.
    """
    try:
        entry = json.loads(line)
    except json.JSONDecodeError:
        return ("", None, "unparseable result line")

    key = str(entry.get("key", ""))
    if entry.get("error"):
        return (key, None, str(entry["error"]))

    response = entry.get("response") or {}
    texts: list[str] = []
    for cand in response.get("candidates") or []:
        content = cand.get("content") or {}
        for part in content.get("parts") or []:
            text = part.get("text")
            if text:
                texts.append(text)
    raw_text = "".join(texts)
    if not raw_text:
        return (key, None, "empty response")

    data = parse_json(raw_text)
    if not isinstance(data, dict):
        return (key, None, "response is not a JSON object")
    return (key, without_placeholders(data), None)


def without_placeholders(data: dict) -> dict:
    """An answer without the values that hold a placeholder of the privacy filter.

    The night batch keeps no placeholder mapping between submit and collect
    (it would put the removed personal data on disk), so an answer is never
    restored. A value the model built from a removed one cannot be used
    instead: a homepage value (a URL) is dropped, an Impressum field is
    dropped and the rest of the Impressum stays, and a contact form with a
    placeholder anywhere is dropped whole (a hidden field or an action with
    a placeholder would break every later send). Only the filter's exact
    spelling counts (``[TELEFON_1]``), so a field named ``telefon_1`` stays.
    An answer of a job from before the filter holds none and is unchanged.

    Args:
        data: The model's JSON answer.

    Returns:
        The answer without those values.
    """
    kept: dict = {}
    for name, value in data.items():
        if name == "impressum" and isinstance(value, dict):
            value = without_placeholders(value)
        elif has_exact_placeholder(json.dumps(value, ensure_ascii=False)):
            continue
        kept[name] = value
    return kept


# impressum_to_result / form_to_payload now live in enrichment/result_mapping.py
# (single source of truth, imported above); re-exported via __all__ for callers
# and tests that import them from this module.


def _take_ai_links(entry: dict, data: dict, website: str) -> None:
    """Fill the links the heuristic did not find from the AI's homepage answer.

    A page can steer the answer to a stranger's Impressum or form, so the
    AI's URLs count only on the firm's own site: its *website* or the
    homepage it redirects to (``entry["final_url"]``).

    Args:
        entry: The firm's session entry; gets ``impressum_url`` and
            ``contact_form_url`` when it has none yet.
        data: The AI's homepage answer.
        website: The firm's website.
    """
    for key in ("impressum_url", "contact_form_url"):
        value = data.get(key)
        if not (isinstance(value, str) and value.startswith("http")) or entry.get(key):
            continue
        if not same_site(value, website, entry.get("final_url")):
            logger.warning(f"{key} {value} is not on the site of {website}, not fetched")
            continue
        entry[key] = value


# ---------------------------------------------------------------------------
# Session persistence
# ---------------------------------------------------------------------------


def sessions_dir() -> Path:
    """Return (and create) the batch session directory under app data."""
    from shared.paths import get_app_data_dir

    path = get_app_data_dir() / SESSIONS_SUBDIR
    path.mkdir(parents=True, exist_ok=True)
    return path


def save_session(session: dict) -> Path:
    """Write *session* to its file (``session["file"]``) atomically-ish."""
    path = Path(session["file"])
    tmp = path.with_suffix(".tmp")
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(session, fh, ensure_ascii=False, indent=1)
    tmp.replace(path)
    return path


def _rebase_pending_files(session: dict) -> None:
    """Repoint pending chunk paths that no longer exist to the sessions dir.

    Sessions store absolute chunk paths from submit time. When the app folder
    moves (portable install copied to another drive/PC, folder renamed), those
    paths go stale while the chunk files still sit next to the session file —
    and ``_submit_pending_files`` would silently drop every "missing" chunk,
    losing the whole scrape. Rebase by filename onto the current sessions dir;
    paths that exist (or have no local counterpart) are left untouched.
    """
    pending = session.get("pending_files", [])
    local_dir = sessions_dir()
    rebased: list[str] = []
    moved = 0
    for path_str in pending:
        path = Path(path_str)
        if not path.exists():
            local = local_dir / path.name
            if local.exists():
                path = local
                moved += 1
        rebased.append(str(path))
    if moved:
        logger.info(
            f"Rebased {moved} pending chunk path(s) onto {local_dir} "
            f"(app folder moved since submit)"
        )
    session["pending_files"] = rebased
    for info in (session.get("create_unknown") or {}).values():
        local = local_dir / Path(info["file"]).name
        if not Path(info["file"]).exists() and local.exists():
            info["file"] = str(local)


def cleanup_stale_chunks(open_session: Optional[dict]) -> tuple[int, float]:
    """Delete request chunk files no longer referenced by the open session.

    Chunk files are only needed while they wait in ``pending_files``: once a
    batch job is created the content lives with Gemini, and terminal sessions
    need no chunks at all. Nothing ever deleted them, so ``batch_sessions/``
    grew without bound (~1 GB observed). Session JSON files are kept — they
    are small and useful for debugging.

    Args:
        open_session: The currently open session (its ``pending_files`` and
            the chunks of its ``create_unknown`` are protected), or None when
            no session is open.

    Returns:
        Tuple ``(files_deleted, megabytes_freed)``.
    """
    keep: set[str] = set()
    if open_session:
        keep = {Path(p).name for p in open_session.get("pending_files", [])}
        # A create without an answer may have to be sent again.
        keep |= {Path(info["file"]).name
                 for info in (open_session.get("create_unknown") or {}).values()}
    deleted = 0
    freed = 0
    for path in sessions_dir().glob("requests_*.jsonl"):
        if path.name in keep:
            continue
        try:
            size = path.stat().st_size
            path.unlink()
        except OSError as exc:
            logger.warning(f"Cannot delete stale chunk {path.name}: {exc}")
            continue
        deleted += 1
        freed += size
    return deleted, freed / 1_048_576


def reset_all_sessions() -> tuple[int, float]:
    """Delete EVERY batch session file and request chunk on disk.

    A hard reset of ``data/batch_sessions/``: removes all ``session_*.json``
    and all ``requests_*.jsonl`` files, regardless of phase. Use when heavy
    pre-fix chunks (the old 1000-request / 20 MB files) keep an install from
    starting a fresh run — they can be re-queued by the auto-cycle and fail
    the enqueued-tokens quota forever. After this the next Submit begins from
    a clean slate; any un-collected results of an open session are discarded.

    Returns:
        Tuple ``(files_deleted, megabytes_freed)``.
    """
    deleted = 0
    freed = 0
    for pattern in ("session_*.json", "requests_*.jsonl"):
        for path in sessions_dir().glob(pattern):
            try:
                size = path.stat().st_size
                path.unlink()
            except OSError as exc:
                logger.warning(f"Cannot delete batch file {path.name}: {exc}")
                continue
            deleted += 1
            freed += size
    return deleted, freed / 1_048_576


def load_open_session() -> Optional[dict]:
    """Return the most recent session whose phase is not terminal, or None.

    Sessions written before chunked submission (single ``job_name`` key) are
    upgraded in-memory to the multi-job format (``jobs`` + ``pending_files``).
    Pending chunk paths made stale by a moved app folder are rebased onto the
    current sessions dir (see :func:`_rebase_pending_files`).
    """
    candidates = sorted(sessions_dir().glob("session_*.json"), reverse=True)
    for path in candidates:
        try:
            with open(path, encoding="utf-8") as fh:
                session = json.load(fh)
        except Exception as exc:
            logger.warning(f"Cannot read batch session {path}: {exc}")
            continue
        if session.get("phase") not in ("done", "failed"):
            session["file"] = str(path)
            session.setdefault("create_unknown", {})
            if "jobs" not in session:
                job_name = session.get("job_name", "")
                session["jobs"] = [{"name": job_name}] if job_name else []
            session.setdefault("pending_files", [])
            _rebase_pending_files(session)
            return session
    return None


class _ChunkWriter:
    """Streams JSONL request lines into size-capped chunk files.

    A company's requests (hp + ic) are always added together so they never
    split across chunks — Collect applies results per round, and chunk-level
    job failures then affect whole companies, not half of one.
    """

    def __init__(
        self,
        directory: Path,
        stamp: str,
        round_no: int,
        max_requests: int = 1000,
        max_bytes: int = 20 * 1024 * 1024,
    ) -> None:
        self._dir = directory
        self._stamp = stamp
        self._round = round_no
        self._max_requests = max_requests
        self._max_bytes = max_bytes
        self._paths: list[str] = []
        self._fh: Optional[TextIO] = None
        self._requests = 0
        self._bytes = 0

    def _rotate(self) -> TextIO:
        """Close the current chunk file and open the next one; returns it."""
        if self._fh is not None:
            self._fh.close()
            self._fh = None
        idx = len(self._paths) + 1
        path = self._dir / f"requests_{self._stamp}_r{self._round}_c{idx:03d}.jsonl"
        fh = open(path, "w", encoding="utf-8")
        self._fh = fh
        self._paths.append(str(path))
        self._requests = 0
        self._bytes = 0
        return fh

    def add(self, lines: list[str]) -> None:
        """Write one company's request lines (atomically into one chunk)."""
        size = sum(len(line.encode("utf-8")) + 1 for line in lines)
        fh = self._fh
        if fh is None or (
            self._requests > 0
            and (
                self._requests + len(lines) > self._max_requests
                or self._bytes + size > self._max_bytes
            )
        ):
            fh = self._rotate()
        for line in lines:
            fh.write(line + "\n")
        self._requests += len(lines)
        self._bytes += size

    def close(self) -> list[str]:
        """Close the current file and return all chunk paths (may be empty)."""
        if self._fh is not None:
            self._fh.close()
            self._fh = None
        return list(self._paths)

    def discard(self) -> None:
        """Close and delete every chunk written so far (aborted run)."""
        self.close()
        for path in self._paths:
            Path(path).unlink(missing_ok=True)
        self._paths = []


def _read_valid_jsonl(path: Path) -> list[str]:
    """Read a JSONL file, re-joining lines split by raw line separators.

    Defends against the historical bug where raw U+2028/U+2029/U+0085 inside a
    prompt split one request across physical lines (now prevented at write time
    by :func:`build_jsonl_line`). Consecutive fragments are greedily joined with
    a space until each parses as JSON; unrecoverable fragments (e.g. a request
    split across a file boundary) are dropped with a warning.

    Args:
        path: JSONL file to read.

    Returns:
        List of valid single-line JSON request strings.
    """
    objs: list[str] = []
    buf = ""
    dropped = 0
    for raw in path.read_text(encoding="utf-8").split("\n"):
        if not raw and not buf:
            continue
        buf = (buf + " " + raw) if buf else raw
        try:
            json.loads(buf)
            objs.append(buf)
            buf = ""
        except json.JSONDecodeError:
            continue
    if buf.strip():
        dropped += 1
    if dropped:
        logger.warning(f"{path.name}: dropped {dropped} unrecoverable request line(s)")
    return objs


def resplit_pending_file(path_str: str, max_requests: int) -> list[str]:
    """Sanitise and size-cap a pending JSONL chunk in place.

    Two jobs in one pass, both without re-scraping:
      1. Re-join any request split across physical lines by a raw line
         separator and drop unrecoverable fragments (legacy corruption).
      2. Split the result into ``…_pNN.jsonl`` parts of at most *max_requests*
         lines so each batch job fits the enqueued-tokens quota.

    A file that is already clean AND already small enough is returned as-is
    (no rewrite). The original is deleted whenever parts are written.

    Args:
        path_str: Path to the pending JSONL chunk.
        max_requests: Lines per resulting part.

    Returns:
        Replacement part paths, or ``[path_str]`` when untouched / on error.
    """
    path = Path(path_str)
    try:
        objs = _read_valid_jsonl(path)
    except Exception as exc:
        logger.warning(f"Cannot read {path} for resplit: {exc}")
        return [path_str]
    if not objs:
        path.unlink(missing_ok=True)
        return []

    raw_physical = path.read_text(encoding="utf-8").count("\n")
    clean = len(objs) == raw_physical
    if clean and len(objs) <= max_requests:
        return [path_str]

    parts: list[str] = []
    for i in range(0, len(objs), max_requests):
        part = path.with_name(f"{path.stem}_p{i // max_requests + 1:02d}.jsonl")
        part.write_text("\n".join(objs[i:i + max_requests]) + "\n", encoding="utf-8")
        parts.append(str(part))
    path.unlink(missing_ok=True)
    logger.info(f"Re-split {path.name} ({len(objs)} req) into {len(parts)} part(s)")
    return parts


# ---------------------------------------------------------------------------
# Shared worker plumbing
# ---------------------------------------------------------------------------


def _open_dedicated_db(shared_db):
    """Open a thread-private DB connection mirroring *shared_db*.

    Returns:
        Tuple ``(db, own)`` — *db* to use, *own* to disconnect (may be None
        when the dedicated connection could not be opened).
    """
    try:
        if hasattr(shared_db, "config") and shared_db.config:
            from database.connection import Database
            own = Database(shared_db.config)
            # quiet=True: this is a secondary connection. Running DDL
            # here (e.g. ALTER TABLE … ADD COLUMN IF NOT EXISTS) needs an ACCESS
            # EXCLUSIVE lock the main idle-in-transaction connection blocks,
            # which froze Submit forever right after "Database connected".
            own.connect(quiet=True)
            return own, own
    except Exception as exc:
        logger.warning(f"Could not open dedicated DB connection: {exc}, using shared")
    return shared_db, None


class _BatchWorkerBase(QThread):
    """Common signals, logging, API-key/client and prompt plumbing.

    The final-stats signal is named ``finished_stats`` (not ``finished``) so
    it does not shadow the built-in ``QThread.finished`` used by the UI for
    safe worker disposal.
    """

    progress = pyqtSignal(int, int)
    log_line = pyqtSignal(str)
    stats_updated = pyqtSignal(dict)
    finished_stats = pyqtSignal(dict)

    def __init__(self, config: UnifiedEnrichmentConfig, db_manager) -> None:
        """Initialise the worker.

        Args:
            config: Same config as the interactive unified enricher.
            db_manager: Database (already connected).
        """
        super().__init__()
        self._config = config
        self._db = db_manager
        self._running = True
        self._prompts: dict[str, str] = {}
        # Batch API clients by key fingerprint; the entry that creates jobs.
        self._clients: dict[str, object] = {}
        self._submit_fp = ""
        self._submit_model = ""
        # The privacy filter's switch, read once per run by _filter_ready().
        self._filter_on = False

    def stop(self) -> None:
        """Request a graceful stop."""
        self._running = False

    def _log(self, message: str) -> None:
        logger.info(message)
        self.log_line.emit(message)

    def _api_call(self, what: str, fn, *args, **kwargs):
        """Instance wrapper around :func:`api_call_with_retry` (stop-aware)."""
        return api_call_with_retry(
            fn, *args,
            label=what,
            is_running=lambda: self._running,
            log=self._log,
            **kwargs,
        )

    def _filter_ready(self, stats: dict) -> bool:
        """Read the privacy filter's switch; when on, load the filter now.

        Before anything is scraped or submitted (Collect submits pending
        chunks and round 2): with the switch on and the
        filter unavailable the run stops with its message, and nothing is sent.

        Args:
            stats: The run's stats; ``error`` is set when the run must stop.

        Returns:
            False when the run must stop.
        """
        llm = self._config.llm
        self._filter_on = bool(llm is not None and llm.privacy_filter())
        if not self._filter_on:
            return True
        try:
            ensure_ready()
        except LLMError as exc:
            if exc.kind is not ErrorKind.PRIVACY_GATE:
                raise
            text = tr(K.enrichment.batch_stopped_privacy_filter)
            logger.warning(f"Night batch stopped, privacy filter unavailable: {exc.db_message}")
            self._log(text)
            stats["error"] = text
            return False
        return True

    def _filtered(self, values: dict[str, str], policy: Policy, firm: str) -> dict[str, str]:
        """*values* through the privacy filter while its switch is on.

        Args:
            values: The page text for the prompt's slots.
            policy: As the interactive counterpart of the request (table 2a).
            firm: The firm's own name, never removed as a person.
        """
        if not self._filter_on:
            return values
        return redact(values, policy, keep=[firm]).values

    def _gemini_entries(self) -> list:
        """The Gemini entries of the AI list, in list order."""
        llm = self._config.llm
        entries = llm.entries.entries if llm is not None else []
        return [entry for entry in entries if entry.provider == "gemini"]

    def _make_client(self):
        """The Batch API client of the first Gemini entry, or None (logged).

        It creates the jobs; ``self._submit_fp`` names its key in the session.
        """
        if self._config.llm is not None:
            # A key or model fixed since the last run is tried again.
            self._config.llm.entries.reprobe()
        entries = self._gemini_entries()
        if not entries:
            llm = self._config.llm
            # One message for an empty list, another when only other providers are in it.
            self._log(tr(K.common.ai_needs_gemini_entry,
                         task=tr(K.common.ai_task_batch_enrichment))
                      if llm is not None and llm.entries.entries
                      else tr(K.common.ai_no_entries))
            return None
        entry = entries[0]
        self._submit_fp = key_fingerprint(entry.api_key)
        self._submit_model = entry.model
        return self._client_for_fp(self._submit_fp)

    def _client_for_fp(self, fingerprint: str):
        """The Batch API client of the Gemini entry whose key has *fingerprint*.

        Returns:
            The client (built once, with a timeout), or None when no entry of
            the list has that key any more.
        """
        clients = self._clients
        if fingerprint not in clients:
            entry = next((entry for entry in self._gemini_entries()
                          if key_fingerprint(entry.api_key) == fingerprint), None)
            if entry is None:
                return None
            clients[fingerprint] = batch_client(entry.api_key)
        return clients[fingerprint]

    def _client_for_job(self, jobinfo: dict):
        """The client of the entry that created *jobinfo*; None when its key left."""
        return self._client_for_fp(jobinfo.get("key_fp") or "")

    def _poll_job(self, jobinfo: dict):
        """``batches.get`` of one job with the key that created it.

        A job of a session written before key fingerprints has no ``key_fp``:
        it was created with the first key of the old pool, which need not be
        entry 1 now. The Gemini entries are asked in list order; one whose
        project does not have the job answers 403/404, and the first that
        has it is remembered in *jobinfo*. A rate limit proves nothing about
        the job: the lookup stops there and the next Collect starts it again.

        Returns:
            ``(client, job)``; :data:`LOOKUP_LATER` after a rate limit; None
            when no entry of the list has the job.

        Raises:
            Exception: Any other failure of ``batches.get``.
        """
        if jobinfo.get("key_fp"):
            client = self._client_for_job(jobinfo)
            if client is None:
                return None
            return client, self._api_call("batches.get", client.batches.get,
                                          name=jobinfo["name"])
        for entry in self._gemini_entries():
            fingerprint = key_fingerprint(entry.api_key)
            client = self._client_for_fp(fingerprint)
            try:
                job = self._api_call("batches.get", client.batches.get, name=jobinfo["name"])
            except Exception as exc:
                error = classify_gemini(exc)
                kind = error.kind if error is not None else None
                if kind in _NOT_THIS_PROJECT:
                    continue  # 401/403/404: another project's key, not this job
                if error is not None and error.code == 429:
                    return LOOKUP_LATER
                raise
            jobinfo["key_fp"] = fingerprint
            return client, job
        return None

    def _load_prompts(self) -> bool:
        """Load homepage + combined prompts; emits finished(error) on failure."""
        from shared.paths import get_resource_path
        from shared.industry_taxonomy import inject_categories

        required = {
            "homepage_analyzer": "prompts/homepage_analyzer.txt",
            "impressum_contact_analyzer": "prompts/impressum_contact_analyzer.txt",
        }
        for name, path in required.items():
            try:
                with open(get_resource_path(path), encoding="utf-8") as fh:
                    # Category guide is generated from the taxonomy module
                    # ({industry_categories} placeholder) so prompt and enum
                    # can never drift apart. No-op for prompts without it.
                    self._prompts[name] = inject_categories(fh.read())
            except Exception as exc:
                self._log(f"[ERROR] Cannot read {path}: {exc}")
                self.finished_stats.emit({"error": str(exc)})
                return False
        return True

    # -- prompt builders ----------------------------------------------------

    def _build_hp_prompt(self, raw_html: str, base_url: str, lean: bool, firm: str) -> str:
        """The homepage request (``hp-``), its HTML filtered ``FULL_HTML``.

        Args:
            raw_html: The homepage.
            base_url: Its URL, spliced in unfiltered.
            lean: The heuristic found both links: no links in the prompt.
            firm: The firm's own name, never removed as a person.
        """
        essentials = extract_homepage_essentials(raw_html, include_links=not lean)
        values = self._filtered({"html": essentials}, Policy.FULL_HTML, firm)
        return (
            self._prompts["homepage_analyzer"]
            .replace("{base_url}", base_url)
            .replace("{html}", values["html"])
        )

    def _build_ic_prompt(
        self,
        impressum_text: Optional[str],
        form_html: Optional[str],
        page_url: str,
        firm: str,
    ) -> str:
        """The Impressum and form request (``ic-``/``ic2-``), filtered ``MINIMISE``.

        Names and email addresses stay (they are what it is for), phone
        numbers and IBANs go. The URL is spliced in unfiltered.

        Args:
            impressum_text: The Impressum's text, if fetched.
            form_html: The contact page, if fetched.
            page_url: The contact page's URL.
            firm: The firm's own name, never removed as a person.
        """
        pages = {"impressum_text": impressum_text or "",
                 "form_html": extract_form_essentials(form_html) if form_html else ""}
        values = self._filtered({name: text for name, text in pages.items() if text},
                                Policy.MINIMISE, firm)
        return (
            self._prompts["impressum_contact_analyzer"]
            .replace("{page_url}", page_url or "(not available)")
            .replace("{impressum_text}", values.get("impressum_text", "(not available)"))
            .replace("{form_html}", values.get("form_html", "(not available)"))
        )

    # -- chunk submission -----------------------------------------------------

    def _submit_pending_files(self, client, session: dict, stats: dict) -> bool:
        """Upload pending JSONL chunks and create one batch job per chunk.

        Submits sequentially; on a 429 (batch enqueued-tokens quota) or any
        other refusal the remaining chunks stay in ``session["pending_files"]``
        — the next Collect run retries them once earlier jobs drain the quota.
        A create without an answer parks its chunk (see :meth:`_create_job`).
        The session file is saved after every created job, so a crash or quota
        stop never loses the scrape work.

        Returns:
            True when no pending chunks remain, False when a refusal, a lost
            answer or Stop ended the submission.
        """
        # Re-split any oversized chunks (e.g. sessions created before the
        # chunk size was lowered) so each job fits the enqueued-tokens quota.
        max_req = max(1, int(self._config.batch_chunk_requests))
        resplit: list[str] = []
        for path_str in session.get("pending_files", []):
            resplit.extend(resplit_pending_file(path_str, max_req))
        if resplit != session.get("pending_files"):
            session["pending_files"] = resplit
            save_session(session)

        pending = list(session.get("pending_files", []))
        if not pending:
            return True

        model = session.get("model") or self._submit_model
        for path_str in pending:
            if not self._running:
                save_session(session)
                return False
            path = Path(path_str)
            if not path.exists():
                session["pending_files"].remove(path_str)
                continue
            try:
                uploaded = self._api_call(
                    "files.upload",
                    client.files.upload,
                    file=str(path),
                    config={"display_name": path.stem, "mime_type": "jsonl"},
                )
            except Exception as exc:
                # An upload creates no job: the chunk stays pending.
                self._log(f"[ERROR] files.upload failed ({exc}); "
                          f"{len(session['pending_files'])} chunk(s) stay pending.")
                save_session(session)
                return False
            if not self._create_job(client, session, path, uploaded.name, model, stats):
                save_session(session)
                return False
        save_session(session)
        return True

    def _create_job(self, client, session: dict, path: Path, src: str, model: str,
                    stats: dict) -> bool:
        """Send ``batches.create`` for one uploaded chunk, once.

        Returns:
            True when the job exists; False when it was refused (the chunk
            stays pending) or its outcome is unknown (the chunk is parked in
            ``session["create_unknown"]`` for the next Collect).
        """
        path_str = str(path)
        display_name = f"{path.stem}-{secrets.token_hex(4)}"
        # Parked BEFORE the call and saved: if the app is closed during the
        # request, the next Collect looks the job up instead of paying twice.
        place = session["pending_files"].index(path_str)
        session["pending_files"].remove(path_str)
        unknown = session.setdefault("create_unknown", {})
        unknown[display_name] = {"file": path_str, "key_fp": self._submit_fp}
        save_session(session)
        try:
            job = client.batches.create(model=model, src=src,
                                        config={"display_name": display_name})
        except Exception as exc:
            if refused_by_server(exc):
                del unknown[display_name]
                session["pending_files"].insert(place, path_str)
                self._create_refused(session, exc)
            else:
                self._log(f"⚠ batches.create: no answer ({type(exc).__name__}: "
                          f"{str(exc)[:80]}). The job may exist; the next Collect looks "
                          f"for {display_name} before anything is sent again.")
            return False
        del unknown[display_name]
        session["jobs"].append({"name": job.name, "key_fp": self._submit_fp})
        save_session(session)
        stats["jobs_submitted"] = stats.get("jobs_submitted", 0) + 1
        self._log(
            f"✓ Job {len(session['jobs'])}: {job.name} "
            f"({path.name}, {path.stat().st_size / 1_048_576:.1f} MB)"
        )
        return True

    def _create_refused(self, session: dict, exc: Exception) -> None:
        """Log a 4xx answer to ``batches.create``: nothing was created."""
        remaining = len(session.get("pending_files", []))
        if getattr(exc, "code", None) != 429:
            self._log(f"[ERROR] batches.create refused ({exc}); nothing was created, "
                      f"{remaining} chunk(s) stay pending.")
        elif session.get("jobs"):
            self._log(
                f"⏳ Enqueued-tokens quota full ({len(session['jobs'])} job(s) "
                f"already queued); {remaining} chunk(s) wait for them "
                f"to finish. Auto-cycle resumes them on the next tick."
            )
        else:
            # Nothing queued yet but the very first chunk bounced —
            # the chunk itself is over the per-enqueue ceiling.
            self._log(
                f"⚠ First chunk rejected with 429 on an empty queue — "
                f"the chunk is too large for this tier's enqueued-tokens "
                f"limit. Lower gemini.batch_chunk_requests (now "
                f"{self._config.batch_chunk_requests}); {remaining} "
                f"chunk(s) will be re-split and retried next tick."
            )

    def _resolve_unknown_creates(self, session: dict) -> None:
        """Settle the creates whose answer was lost (``session["create_unknown"]``).

        Each job is looked up by its display name with the key that sent the
        create: found → a job of the session; provably absent (a complete
        listing) → its chunk is pending again; a failed or truncated listing
        → it stays unknown, because submitting a job that exists pays twice.
        """
        unknown = session.setdefault("create_unknown", {})
        for display_name, info in list(unknown.items()):
            client = self._client_for_fp(info.get("key_fp", ""))
            if client is None:
                self._log(f"[WARN] {display_name}: its key is no longer in the AI list.")
                continue
            try:
                job, complete = find_batch_job(client, display_name)
            except Exception as exc:
                self._log(f"[WARN] Looking for {display_name} failed ({exc}); later.")
                continue
            if job is not None:
                session["jobs"].append({"name": job.name, "key_fp": info["key_fp"]})
                self._log(f"✓ {display_name} was created after all: {job.name}")
            elif complete:
                session["pending_files"].append(info["file"])
                self._log(f"{display_name} was never created; its chunk is submitted again.")
            else:
                self._log(f"[WARN] {display_name}: the job list is too long to be sure; later.")
                continue
            del unknown[display_name]
        save_session(session)

    # -- page fetchers (HTTP only, thread-safe) ------------------------------

    @staticmethod
    def _fetch_impressum_text(url: str) -> Optional[str]:
        """Fetch impressum page → condensed plain text (no Gemini)."""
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


# ---------------------------------------------------------------------------
# Phase 1 — SUBMIT
# ---------------------------------------------------------------------------


@dataclass
class _ScrapeOutcome:
    """Scrape-phase result for one company (submit worker, pool thread)."""

    website: str = ""
    name: str = ""
    company_id: int = 0
    company_plz: str = ""
    status: str = "ok"  # ok | fetch_failed | dup | stopped
    final_url: str = ""
    cross_domain: bool = False
    dup_of: str = ""
    impressum_url: Optional[str] = None
    contact_form_url: Optional[str] = None
    heuristic_both: bool = False
    hp_prompt: str = ""
    ic_prompt: str = ""


class BatchSubmitWorker(_BatchWorkerBase):
    """Scrapes companies and submits one Gemini Batch API job (round 1).

    Refuses to run while another batch session is still open — collect (or
    delete) the previous session first.
    """

    def run(self) -> None:
        """Execute the submit phase."""
        stats: dict = {
            "scraped": 0, "fetch_failed": 0, "dups": 0,
            "hp_requests": 0, "ic_requests": 0, "total": 0,
        }
        self._log("🌙 Night-batch SUBMIT started.")
        try:
            self._run_submit(stats)
        except Exception as exc:
            logger.exception(f"Batch submit crashed: {exc}")
            self._log(f"[FATAL] Batch submit crashed: {exc}")
            stats["error"] = str(exc)
        self.finished_stats.emit(stats)

    def _run_submit(self, stats: dict) -> None:
        self._log("Checking for an existing open session…")
        existing = load_open_session()
        deleted, freed_mb = cleanup_stale_chunks(existing)
        if deleted:
            self._log(
                f"🧹 Removed {deleted} stale chunk file(s) from finished "
                f"sessions ({freed_mb:.0f} MB freed)."
            )
        if existing is not None:
            self._log(
                f"[ERROR] Open batch session exists ({existing.get('job_name')}, "
                f"phase={existing.get('phase')}). Collect its results first."
            )
            stats["error"] = "session already open"
            return

        self._log("Resolving the Gemini entry and creating client…")
        client = self._make_client()
        if client is None:
            stats["error"] = "no client"
            return
        self._log("Loading prompt templates…")
        if not (self._load_prompts() and self._filter_ready(stats)):
            stats.setdefault("error", "prompts missing")
            return

        self._log(
            f"Querying companies to enrich from the database "
            f"(limit={self._config.limit}) — this can take a while on a large DB…"
        )
        db, own_db = _open_dedicated_db(self._db)
        try:
            companies = db.enrichment.get_companies_for_unified_enrichment(
                limit=self._config.limit,
                filter_countries=self._config.filter_countries or None,
                filter_industry_tags=self._config.filter_industries or None,
                filter_source_tags=self._config.filter_sources or None,
                filter_plz_list=self._config.filter_plz_list or None,
                overwrite=self._config.overwrite,
                recheck_days=self._config.recheck_days,
            )
        finally:
            if own_db is not None:
                own_db.disconnect()

        total = len(companies)
        stats["total"] = total
        self._log(f"Loaded {total} unique websites for night-batch enrichment")
        if not total:
            return

        # --- Parallel scrape + chunked JSONL write --------------------------
        from concurrent.futures import ThreadPoolExecutor

        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        sess_dir = sessions_dir()
        session: dict = {
            "version": 2,
            "created": datetime.now().isoformat(timespec="seconds"),
            "model": self._submit_model,
            "phase": "scraping",
            "round": 1,
            "jobs": [],
            "pending_files": [],
            "dry_run": self._config.dry_run,
            "overwrite": self._config.overwrite,
            "confidence_threshold": self._config.confidence_threshold,
            "companies": {},
            "fetch_failed": [],
            "file": str(sess_dir / f"session_{stamp}.json"),
        }

        from shared.industry_taxonomy import homepage_response_schema

        workers_n = max(1, int(self._config.parallel_workers or 1))
        redirect_cache = _RedirectCache()
        hp_schema = homepage_response_schema()
        chunks = _ChunkWriter(
            sess_dir, stamp, round_no=1,
            max_requests=self._config.batch_chunk_requests,
            max_bytes=self._config.batch_chunk_mb * 1024 * 1024,
        )
        n_requests = 0
        done = 0
        # Heartbeat: the scrape phase makes no Gemini calls and otherwise logs
        # only individual fetch failures, so a healthy run looks identical to a
        # frozen one (only the progress bar moves). Emit a periodic alive/rate
        # line so a stall — or merely slow going — is visible in the log.
        scrape_start = time.monotonic()
        last_heartbeat = scrape_start

        with ThreadPoolExecutor(
            max_workers=workers_n, thread_name_prefix="batch-scrape"
        ) as pool:
            try:
                for fut in iter_completed_windowed(
                    pool,
                    companies,
                    lambda c: pool.submit(self._safe_scrape, c, redirect_cache),
                    window=workers_n * 4,
                ):
                    out: _ScrapeOutcome = fut.result()
                    done += 1
                    self.progress.emit(done, total)
                    if done % 50 == 0:
                        self.stats_updated.emit(dict(stats))
                    now = time.monotonic()
                    if now - last_heartbeat >= 30:
                        elapsed = now - scrape_start
                        rate = done / elapsed * 60 if elapsed > 0 else 0
                        self._log(
                            f"… scraping {done}/{total} "
                            f"(ok={stats['scraped']} failed={stats['fetch_failed']} "
                            f"dups={stats['dups']}) — {rate:.0f}/min"
                        )
                        last_heartbeat = now

                    if out.status == "stopped" or not self._running:
                        if not self._running:
                            break
                        continue
                    if out.status == "fetch_failed":
                        stats["fetch_failed"] += 1
                        session["fetch_failed"].append(out.website)
                        self._log(f"[{done}/{total}] {out.website} — fetch failed")
                        continue

                    entry: dict = {
                        "name": out.name,
                        "company_id": out.company_id,
                        "company_plz": out.company_plz,
                        "final_url": out.final_url,
                        "cross_domain": out.cross_domain,
                        "impressum_url": out.impressum_url,
                        "contact_form_url": out.contact_form_url,
                        "heuristic_both": out.heuristic_both,
                        "requests": {},
                    }
                    if out.status == "dup":
                        entry["dup_of"] = out.dup_of
                        stats["dups"] += 1
                        session["companies"][out.website] = entry
                        continue

                    n_requests += 1
                    hp_key = f"hp-{n_requests}"
                    lines = [build_jsonl_line(hp_key, out.hp_prompt, hp_schema)]
                    entry["requests"]["hp"] = hp_key
                    stats["hp_requests"] += 1

                    if out.ic_prompt:
                        n_requests += 1
                        ic_key = f"ic-{n_requests}"
                        lines.append(build_jsonl_line(ic_key, out.ic_prompt))
                        entry["requests"]["ic"] = ic_key
                        stats["ic_requests"] += 1

                    chunks.add(lines)
                    session["companies"][out.website] = entry
                    stats["scraped"] += 1
            finally:
                pool.shutdown(wait=False, cancel_futures=True)

        if not self._running:
            self._log("Stopped by user — no batch job submitted.")
            chunks.discard()
            stats["error"] = "stopped"
            return
        if not stats["hp_requests"]:
            self._log("Nothing to submit (all fetches failed or deduped).")
            chunks.discard()
            return

        # --- Save session FIRST, then upload chunks and create jobs ---------
        # A quota error (429) below is non-fatal: the scrape and remaining
        # chunks survive in the session and Collect submits them later.
        session["pending_files"] = chunks.close()
        session["phase"] = "round1_submitted"
        save_session(session)

        total_mb = sum(
            Path(p).stat().st_size for p in session["pending_files"]
        ) / 1_048_576
        self._log(
            f"Submitting {stats['hp_requests'] + stats['ic_requests']} requests "
            f"in {len(session['pending_files'])} chunk(s), {total_mb:.1f} MB total…"
        )
        all_submitted = self._submit_pending_files(client, session, stats)
        stats["jobs_total"] = len(session["jobs"])
        stats["chunks_pending"] = len(session["pending_files"])
        if all_submitted:
            self._log(
                f"✓ All {len(session['jobs'])} batch job(s) submitted. "
                f"Collect results later — typically ready within hours, max 24 h."
            )

    def _safe_scrape(
        self, company: dict, redirect_cache: "_RedirectCache"
    ) -> "_ScrapeOutcome":
        """Run ``_scrape_company``; one broken site must never kill the run.

        Production lesson: a single huge/odd response raised through the pool
        future and crashed the whole submit. Any exception here degrades to a
        fetch_failed outcome instead.
        """
        try:
            return self._scrape_company(company, redirect_cache)
        except Exception as exc:
            logger.exception(
                f"Scrape error for {company.get('website', '')}: {exc}"
            )
            return _ScrapeOutcome(
                website=company.get("website", ""),
                name=company.get("name", ""),
                status="fetch_failed",
            )

    def _scrape_company(
        self, company: dict, redirect_cache: "_RedirectCache"
    ) -> _ScrapeOutcome:
        """HTTP-only scrape of one company (pool thread, no DB, no Gemini)."""
        from shared.http_fetcher import fetch_raw_html, fetch_with_redirect_info

        out = _ScrapeOutcome(
            website=company.get("website", ""), name=company.get("name", ""),
            company_id=int(company.get("id") or 0),
            company_plz=str(company.get("plz") or ""),
        )
        if not self._running:
            out.status = "stopped"
            return out

        fetch_result = fetch_with_redirect_info(out.website, timeout=15)
        if not fetch_result:
            out.status = "fetch_failed"
            return out

        raw_html = fetch_result.html
        out.final_url = fetch_result.final_url
        out.cross_domain = redirect_cache.is_cross_domain_redirect(
            out.website, out.final_url
        )

        # Atomic check-and-set: with parallel scraping a plain lookup→store
        # pair would let two companies on the same final domain both register
        # as primaries and submit duplicate batch requests.
        existing = redirect_cache.register_if_absent(
            out.final_url, {"website": out.website}
        )
        if existing is not None:
            out.status = "dup"
            out.dup_of = existing.get("website", "")
            return out

        pre_impressum, pre_contact = find_links_heuristic(
            raw_html, out.final_url
        )
        out.impressum_url = pre_impressum
        out.contact_form_url = pre_contact
        out.heuristic_both = bool(pre_impressum and pre_contact)

        out.hp_prompt = self._build_hp_prompt(
            raw_html, out.final_url, lean=out.heuristic_both, firm=out.name
        )

        impressum_text = (
            self._fetch_impressum_text(pre_impressum) if pre_impressum else None
        )
        form_html = (
            fetch_raw_html(pre_contact, timeout=15) if pre_contact else None
        )
        if impressum_text or form_html:
            out.ic_prompt = self._build_ic_prompt(
                impressum_text, form_html, pre_contact or "", out.name
            )
        return out


# ---------------------------------------------------------------------------
# Phase 2 — COLLECT
# ---------------------------------------------------------------------------


class BatchCollectWorker(_BatchWorkerBase):
    """Polls the open batch session once; processes results when ready.

    When round-1 results reveal impressum/contact URLs that the heuristic
    missed, the affected pages are scraped now and a round-2 batch job is
    submitted automatically (session stays open — collect again later).
    """

    def run(self) -> None:
        """Execute the collect phase."""
        stats: dict = {
            "processed": 0, "industry_found": 0, "ceo_found": 0,
            "email_found": 0, "form_found": 0, "propagated": 0,
            "request_errors": 0, "round2_submitted": 0, "total": 0,
        }
        self._log("📥 Night-batch COLLECT started.")
        try:
            self._run_collect(stats)
        except Exception as exc:
            logger.exception(f"Batch collect crashed: {exc}")
            self._log(f"[FATAL] Batch collect crashed: {exc}")
            stats["error"] = str(exc)
        self.finished_stats.emit(stats)

    def _run_collect(self, stats: dict) -> None:
        session = load_open_session()
        deleted, freed_mb = cleanup_stale_chunks(session)
        if deleted:
            self._log(
                f"🧹 Removed {deleted} stale chunk file(s) from finished "
                f"sessions ({freed_mb:.0f} MB freed)."
            )
        if session is None:
            self._log("No open batch session found. Submit a night batch first.")
            stats["error"] = "no session"
            return

        client = self._make_client()
        if client is None:
            stats["error"] = "no client"
            return
        if not (self._load_prompts() and self._filter_ready(stats)):
            stats.setdefault("error", "prompts missing")
            return

        # 1. Settle creates whose answer was lost, then submit chunks that
        #    earlier hit the enqueued-tokens quota.
        if session.get("create_unknown"):
            self._resolve_unknown_creates(session)
        if session.get("pending_files"):
            self._log(
                f"Submitting {len(session['pending_files'])} pending chunk(s) first…"
            )
            self._submit_pending_files(client, session, stats)

        # 2. Poll every job of the current round once.
        jobs = session.get("jobs", [])
        if not jobs and not session.get("pending_files") and not session.get("create_unknown"):
            self._log("[ERROR] Session has no jobs and no pending chunks.")
            session["phase"] = "failed"
            save_session(session)
            stats["error"] = "empty session"
            return

        running = 0
        failed = 0
        results: dict = {}
        for jobinfo in jobs:
            polled = self._poll_job(jobinfo)
            if polled is LOOKUP_LATER:
                running += 1
                self._log(f"[WARN] Job {jobinfo['name']}: Gemini rate limit while looking "
                          f"it up; it is looked up again at the next Collect.")
                continue
            if polled is None:
                running += 1
                self._log(f"[WARN] Job {jobinfo['name']}: no Gemini entry of the AI list has "
                          f"it (its key was removed?); add the key again to collect it.")
                continue
            job_client, job = polled
            state = str(getattr(job.state, "name", job.state))
            if state in _FAILED_STATES:
                failed += 1
                self._log(
                    f"[WARN] Job {jobinfo['name']} ended in {state}: {job.error} — "
                    f"its companies will be re-enriched after the recheck cooldown."
                )
            elif state in _DONE_STATES:
                part = self._download_results(job_client, job)
                if part:
                    results.update(part)
            else:
                running += 1

        save_session(session)  # the key fingerprints found for old jobs
        pending = (len(session.get("pending_files", []))
                   + len(session.get("create_unknown", {})))
        if running or pending:
            self._log(
                f"Not ready: {len(jobs) - running - failed}/{len(jobs)} job(s) done, "
                f"{running} running, {failed} failed, {pending} chunk(s) pending "
                f"quota. Try Collect again later."
            )
            stats["state"] = f"{running} running / {pending} pending"
            return

        if failed and not results:
            self._log("[ERROR] All batch jobs failed — closing session.")
            session["phase"] = "failed"
            save_session(session)
            stats["error"] = "all jobs failed"
            return

        self._log(
            f"Downloaded {len(results)} result lines from {len(jobs) - failed} job(s)"
            + (f" ({failed} job(s) failed)" if failed else "")
        )

        db, own_db = _open_dedicated_db(self._db)
        try:
            self._apply_results(client, db, session, results, stats)
        finally:
            if own_db is not None:
                own_db.disconnect()

    def _download_results(self, client, job) -> Optional[dict]:
        """Download and parse one job's result file → {key: (data, error)}."""
        dest = getattr(job, "dest", None)
        lines: list[str] = []
        if dest is not None and getattr(dest, "file_name", None):
            content = self._api_call(
                "files.download", client.files.download, file=dest.file_name
            )
            lines = content.decode("utf-8").splitlines()
        elif dest is not None and getattr(dest, "inlined_responses", None):
            # Defensive: we always submit via file, but handle inline anyway.
            for resp in dest.inlined_responses:
                lines.append(resp.model_dump_json())
        else:
            self._log(f"[WARN] Job {job.name} has no result destination.")
            return None

        results: dict = {}
        for line in lines:
            if not line.strip():
                continue
            key, data, error = parse_result_line(line)
            if key:
                results[key] = (data, error)
        return results

    def _apply_results(
        self, client, db, session: dict, results: dict, stats: dict
    ) -> None:
        """Write results to DB; submit round 2 when needed."""
        from shared.industry_taxonomy import normalize_category

        companies: dict = session.get("companies", {})
        dry_run = bool(session.get("dry_run"))
        overwrite_contacts = bool(session.get("overwrite"))
        threshold = float(session.get("confidence_threshold", 0.7))
        is_round1 = int(session.get("round", 1)) == 1
        stats["total"] = len(companies)

        # website → result_data written this pass (for dup propagation)
        written: dict[str, dict] = {}
        round2: list[tuple[str, dict]] = []  # (website, entry) needing round 2
        done = 0

        for website, entry in companies.items():
            if not self._running:
                self._log("Stopped by user.")
                break
            done += 1
            self.progress.emit(done, stats["total"])
            # Cooldown stamp for every attempted website (incl. dups) so
            # re-runs skip them for recheck_days.
            if not dry_run:
                db.enrichment.mark_unified_checked(website)
            if entry.get("dup_of"):
                continue

            result_data: dict = {}
            form_payload: Optional[dict] = None
            # Reset per company: leaking a decision from the previous iteration
            # would rename the wrong company.
            name_decision = None
            contact_url = entry.get("contact_form_url")

            # --- homepage result (round 1 only) -----------------------------
            hp_key = entry.get("requests", {}).get("hp")
            if hp_key and hp_key in results:
                data, error = results[hp_key]
                if error:
                    stats["request_errors"] += 1
                    self._log(f"  {website}: hp error — {error}")
                elif isinstance(data, dict):
                    category = normalize_category(data.get("industry_category"))
                    if category:
                        result_data["industry_ai_category"] = category
                        result_data["industry_ai_subcategory"] = (
                            data.get("industry_subcategory") or ""
                        ).strip()
                        stats["industry_found"] += 1
                    if not entry.get("heuristic_both"):
                        # Gemini link results are only meaningful when the
                        # full (link-bearing) prompt was sent.
                        _take_ai_links(entry, data, website)
                        contact_url = entry.get("contact_form_url")
                if entry.get("impressum_url"):
                    result_data["impressum_url"] = entry["impressum_url"]

            # --- impressum+form result --------------------------------------
            ic_key = entry.get("requests", {}).get("ic")
            if ic_key and ic_key in results:
                data, error = results[ic_key]
                if error:
                    stats["request_errors"] += 1
                    self._log(f"  {website}: ic error — {error}")
                elif isinstance(data, dict):
                    imp = data.get("impressum")
                    if isinstance(imp, dict):
                        imp_result, flags = impressum_to_result(imp, threshold)
                        result_data.update(imp_result)
                        stats["ceo_found"] += int(flags["ceo_found"])
                        stats["email_found"] += int(flags["email_found"])
                        # Judged here, applied id-scoped below — never through
                        # result_data, which is broadcast website-wide.
                        raw_name, is_branch = parse_name_candidate(imp)
                        if raw_name:
                            name_decision = decide_company_name(
                                raw_name,
                                current_name=entry.get("name", ""),
                                website=website,
                                impressum_url=entry.get("impressum_url") or "",
                                final_url=entry.get("final_url") or "",
                                cross_domain=bool(entry.get("cross_domain")),
                                company_plz=str(entry.get("company_plz") or ""),
                                impressum_plz=str(imp_result.get("plz") or ""),
                                is_branch=is_branch,
                            )
                    form = data.get("contact_form")
                    if isinstance(form, dict):
                        form_payload = form_to_payload(form, contact_url or "")
                        if form_payload:
                            stats["form_found"] += 1
            elif is_round1 and not ic_key and (
                entry.get("impressum_url") or entry.get("contact_form_url")
            ):
                # URLs discovered by Gemini in round 1 — needs a round-2 request.
                round2.append((website, entry))

            # --- DB writes ---------------------------------------------------
            # One bad row must never abort the whole collect: a single failing
            # write (e.g. an over-long value, a constraint hit) is logged and
            # skipped so the remaining thousands of companies — and the session
            # close — still go through. Without this the pass crashed on the
            # first bad row and re-crashed on every retry (stuck session).
            wrote_ok = False
            if not dry_run:
                try:
                    if form_payload is not None:
                        db.forms.upsert_contact_form_for_website(website, form_payload)
                    if result_data:
                        count = db.enrichment.update_company_unified_enrichment(
                            website, result_data, overwrite_contacts=overwrite_contacts
                        )
                        if count > 1:
                            stats["propagated"] += count - 1
                    if entry.get("cross_domain") and entry.get("final_url"):
                        db.enrichment.save_company_final_url(website, entry["final_url"])
                    # Sessions written by an older version carry no company_id;
                    # those simply skip the rename.
                    if (
                        name_decision is not None and name_decision.accept
                        and entry.get("company_id")
                    ):
                        outcome, previous = db.companies.update_company_name_from_impressum(
                            int(entry["company_id"]), name_decision.name,
                            website_variants(website),
                        )
                        if outcome == "updated":
                            stats["name_fixed"] = stats.get("name_fixed", 0) + 1
                            self._log(
                                f"  {website}: name '{previous}' → "
                                f"'{name_decision.name}' ({name_decision.reason})"
                            )
                    wrote_ok = True
                except Exception as exc:
                    stats["request_errors"] += 1
                    self._log(f"  {website}: DB write skipped — {exc}")
                    try:
                        db.conn.rollback()
                    except Exception:
                        pass
            else:
                wrote_ok = True
            if result_data and wrote_ok:
                written[website] = result_data
            stats["processed"] += 1

        # --- redirect duplicates: copy the primary's result ------------------
        if not dry_run:
            for website, entry in companies.items():
                primary = entry.get("dup_of")
                if primary and primary in written:
                    count = db.enrichment.update_company_unified_enrichment(
                        website,
                        written[primary],
                        overwrite_contacts=overwrite_contacts,
                    )
                    stats["propagated"] += max(count, 1)

            # Fetch-failed websites were attempted at submit time — stamp them
            # too so they rest until the next recheck window.
            for website in session.get("fetch_failed", []):
                db.enrichment.mark_unified_checked(website)

        # --- round 2 ----------------------------------------------------------
        if round2 and self._running and is_round1:
            self._submit_round2(client, session, round2, stats)
        else:
            session["phase"] = "done"
            session["jobs"] = []
            session["pending_files"] = []
            save_session(session)
            self._log(
                f"✓ Batch session complete. processed={stats['processed']} "
                f"industry={stats['industry_found']} ceo={stats['ceo_found']} "
                f"email={stats['email_found']} form={stats['form_found']} "
                f"propagated={stats['propagated']} errors={stats['request_errors']}"
            )

    def _submit_round2(
        self, client, session: dict, round2: list, stats: dict
    ) -> None:
        """Scrape Gemini-discovered pages and submit the round-2 batch job(s)."""
        from concurrent.futures import ThreadPoolExecutor
        from shared.http_fetcher import fetch_raw_html

        self._log(f"Round 2: scraping {len(round2)} companies whose URLs came from Gemini…")
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        chunks = _ChunkWriter(
            sessions_dir(), stamp, round_no=2,
            max_requests=self._config.batch_chunk_requests,
            max_bytes=self._config.batch_chunk_mb * 1024 * 1024,
        )

        def scrape(item):
            website, entry = item
            if not self._running:
                return website, None
            try:
                imp_url = entry.get("impressum_url")
                form_url = entry.get("contact_form_url")
                impressum_text = (
                    self._fetch_impressum_text(imp_url) if imp_url else None
                )
                form_html = fetch_raw_html(form_url, timeout=15) if form_url else None
                if not impressum_text and not form_html:
                    return website, None
                return website, self._build_ic_prompt(
                    impressum_text, form_html, form_url or "", entry.get("name", "")
                )
            except Exception as exc:
                logger.exception(f"Round-2 scrape error for {website}: {exc}")
                return website, None

        n = 0
        workers_n = max(1, int(self._config.parallel_workers or 1))
        with ThreadPoolExecutor(
            max_workers=workers_n, thread_name_prefix="batch-r2"
        ) as pool:
            try:
                for fut in iter_completed_windowed(
                    pool,
                    round2,
                    lambda item: pool.submit(scrape, item),
                    window=workers_n * 4,
                ):
                    website, prompt = fut.result()
                    if prompt:
                        n += 1
                        ic_key = f"ic2-{n}"
                        chunks.add([build_jsonl_line(ic_key, prompt)])
                        session["companies"][website]["requests"]["ic"] = ic_key
            finally:
                pool.shutdown(wait=False, cancel_futures=True)

        if not self._running or n == 0:
            chunks.discard()
            session["phase"] = "done"
            session["jobs"] = []
            save_session(session)
            self._log("Round 2 skipped (nothing scrapeable). Session closed.")
            return

        # Round-1 jobs are fully applied — replace them with the round-2 set.
        session["jobs"] = []
        session["pending_files"] = chunks.close()
        session["round"] = 2
        session["phase"] = "round2_submitted"
        save_session(session)
        stats["round2_submitted"] = n
        self._submit_pending_files(client, session, stats)
        self._log(
            f"✓ Round 2: {n} request(s) in {len(session['jobs'])} job(s)"
            + (
                f" + {len(session['pending_files'])} pending chunk(s)"
                if session.get("pending_files") else ""
            )
            + ". Collect again later to finish these companies."
        )


# Re-export for UI convenience
__all__ = [
    "BatchSubmitWorker",
    "BatchCollectWorker",
    "UnifiedEnrichmentConfig",
    "load_open_session",
    "reset_all_sessions",
    "build_jsonl_line",
    "parse_result_line",
    "impressum_to_result",
    "form_to_payload",
]
