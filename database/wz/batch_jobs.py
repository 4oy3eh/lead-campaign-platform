"""WZ 2025 batch jobs: Gemini Batch API jobs and their requests.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

from database.wz.base import WzStoreBase

if TYPE_CHECKING:
    # These methods use helpers of sibling mixins, so they run on the
    # composed store only (``self: WzStore``).
    from database.wz.store import WzStore


class WzBatchJobs(WzStoreBase):
    """Batch jobs of a run, their requests, results and resolution."""

    # -------------------------------------------------------------------------
    # WZ 2025: reads and Gemini batch-job state for the batch runner
    # (enrichment/wz_classifier/batch.py)
    # -------------------------------------------------------------------------

    #: Outcomes a resolved wz_batch_requests row can record: the stored
    #: verdict, or ``released`` when the request went back to the queue
    #: without a result (its job was cancelled or never created).
    WZ_BATCH_OUTCOMES: tuple[str, ...] = WzStoreBase.WZ_OUTCOMES + ("released",)

    #: Columns update_wz_batch_job may set.
    _WZ_JOB_FIELDS = frozenset(
        {"job_name", "input_file", "result_file", "results_path",
         "results_sha256", "state", "error", "key_fp"}
    )
    #: Timestamps update_wz_batch_job may stamp with NOW(), once.
    _WZ_JOB_STAMPS = frozenset({"submitted_at", "completed_at"})
    #: Keys one request dict given to create_wz_batch_job carries.
    _WZ_REQUEST_KEYS = (
        "website", "request_key", "is_primary", "content_hash", "language",
        "score_margin", "candidates",
    )


    def create_wz_batch_job(
        self,
        run_id: int,
        display_name: str,
        requests: list[dict],
        *,
        worst_case_usd: float = 0.0,
        estimated_usd: float = 0.0,
        estimated_tokens: int | None = None,
        host: str | None = None,
        task: str = "judge",
        model: str | None = None,
        prompt_sha256: str | None = None,
    ) -> int:
        """Record a Gemini batch job and its requests before anything is sent.

        One transaction. From the commit on, the requests' websites count as
        in flight (:meth:`get_wz_open_batch_websites`) and nothing is lost
        when the PC restarts between submitting and polling.

        Args:
            run_id: The run the job judges for.
            display_name: Unique name the job carries at Google as well, so
                a job whose creation was cut off can be found again.
            requests: One dict per website with ``website``, ``request_key``
                (the JSONL line key; websites with identical documents share
                one line and one key), ``is_primary`` (exactly one website
                per key carries the line's tokens), ``content_hash``,
                ``language``, ``score_margin`` and ``candidates``
                (``[(code, cosine), ...]`` exactly as offered to the judge).
            worst_case_usd: Cost if every line ran to its output ceiling.
            estimated_usd: Expected cost.
            estimated_tokens: Input tokens the job puts in the key's batch
                queue, as estimated against the enqueued-token limit.
            host: The PC that submits.
            task: ``judge`` (WZ verdicts) or ``contacts`` (Impressum
                contacts, stored apart from the verdicts).
            model: The model the job runs; a job holds one model.
            prompt_sha256: The contacts prompt's sha256, for a contacts job.

        Returns:
            The job id.

        Raises:
            ValueError: A request lacks a field, a website appears twice, a
                key has not exactly one primary website, or the run does not
                exist.
        """
        from decimal import Decimal

        from psycopg2.extras import execute_values

        values = []
        seen: set[str] = set()
        primaries: dict[str, int] = {}
        for request in requests:
            missing = [key for key in self._WZ_REQUEST_KEYS if key not in request]
            if missing or not request["website"] or not request["request_key"]:
                raise ValueError(f"WZ batch request lacks {missing or 'a value'}")
            if request["website"] in seen:
                raise ValueError(f"website {request['website']!r} appears twice")
            seen.add(request["website"])
            key = request["request_key"]
            primaries[key] = primaries.get(key, 0) + int(bool(request["is_primary"]))
            candidates = [[str(code), float(score)]
                          for code, score in request["candidates"]]
            values.append((
                request["website"], key, bool(request["is_primary"]),
                request["content_hash"] or "", request["language"] or "",
                request["score_margin"], json.dumps(candidates),
            ))
        wrong = sorted(key for key, count in primaries.items() if count != 1)
        if wrong:
            raise ValueError(f"WZ batch keys without exactly one primary: {wrong}")
        if task not in self.WZ_JOB_TASKS:
            raise ValueError(f"task {task!r} is not one of {self.WZ_JOB_TASKS}")
        with self._wz_transaction() as cursor:
            cursor.execute("SELECT 1 FROM wz_runs WHERE id = %s", (run_id,))
            if cursor.fetchone() is None:
                raise ValueError(f"WZ run {run_id} does not exist")
            cursor.execute(
                """
                INSERT INTO wz_batch_jobs (run_id, display_name, request_count,
                    website_count, worst_case_usd, estimated_usd,
                    estimated_tokens, host, task, model, prompt_sha256)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING id
                """,
                (run_id, display_name, len(primaries), len(values),
                 Decimal(str(round(worst_case_usd, 5))),
                 Decimal(str(round(estimated_usd, 5))),
                 None if estimated_tokens is None else int(estimated_tokens),
                 host, task, model, prompt_sha256),
            )
            job_id = int(cursor.fetchone()[0])
            if values:
                execute_values(
                    cursor,
                    "INSERT INTO wz_batch_requests (job_id, website, request_key, "
                    "is_primary, content_hash, language, score_margin, "
                    "candidates) VALUES %s",
                    [(job_id, *value) for value in values],
                    template="(%s, %s, %s, %s, %s, %s, %s, %s::jsonb)",
                )
            return job_id

    def update_wz_batch_job(
        self,
        job_id: int,
        fields: dict | None = None,
        stamp: tuple[str, ...] = (),
        only_unresolved: bool = False,
    ) -> bool:
        """Record progress of a batch job.

        Args:
            job_id: The job.
            fields: New values for any of ``job_name``, ``input_file``,
                ``result_file``, ``results_path`` / ``results_sha256`` (the
                downloaded results, saved locally before they are parsed),
                ``state``, ``error`` and ``key_fp`` (the fingerprint of the
                Gemini key the job is created with; revision 0002).
            stamp: Any of ``submitted_at`` and ``completed_at`` to set to
                now; a timestamp already set is kept.
            only_unresolved: Write only while the job is unresolved, in the
                same statement that checks it. The submitter uses it so a
                job another process released meanwhile (``batch abandon``,
                orphan recovery) is never brought back to life.

        Returns:
            Whether the row was written; False only with *only_unresolved*,
            when the job was resolved already.

        Raises:
            ValueError: A field or stamp is unknown, or the job does not
                exist.
        """
        fields = dict(fields or {})
        unknown = ((set(fields) - self._WZ_JOB_FIELDS)
                   | (set(stamp) - self._WZ_JOB_STAMPS))
        if unknown:
            raise ValueError(f"unknown WZ batch job field(s) {sorted(unknown)}")
        assignments = [f"{column} = %s" for column in fields]
        assignments += [f"{column} = COALESCE({column}, NOW())" for column in stamp]
        assignments.append("updated_at = NOW()")
        guard = " AND resolved_at IS NULL" if only_unresolved else ""
        with self._wz_transaction() as cursor:
            cursor.execute(
                f"UPDATE wz_batch_jobs SET {', '.join(assignments)} "
                f"WHERE id = %s{guard}",
                (*fields.values(), job_id),
            )
            if cursor.rowcount:
                return True
            cursor.execute("SELECT 1 FROM wz_batch_jobs WHERE id = %s", (job_id,))
            if cursor.fetchone() is None:
                raise ValueError(f"WZ batch job {job_id} does not exist")
            return False

    def get_wz_batch_jobs(
        self, run_id: int | None = None, unresolved_only: bool = False,
        task: str | None = None,
    ) -> list[dict]:
        """Return batch jobs, oldest first.

        Args:
            run_id: Only this run's jobs, or None for all.
            unresolved_only: Only jobs with requests still open.
            task: Only ``judge`` or only ``contacts`` jobs; None for both.

        Returns:
            Dicts with every ``wz_batch_jobs`` column (money as floats; an
            ``estimated_tokens`` of None for a job recorded before that
            column existed) plus ``open_requests``, websites whose request
            is not resolved yet, and ``judge_model``, the run's model. A job
            recorded before tasks existed reads as ``task`` ``judge`` with
            ``model`` the run's judge model.
        """
        rows = self._wz_read(
            """
            SELECT j.*, r.judge_model,
                   (SELECT count(*) FROM wz_batch_requests q
                    WHERE q.job_id = j.id
                      AND q.resolved_at IS NULL) AS open_requests
            FROM wz_batch_jobs j
            JOIN wz_runs r ON r.id = j.run_id
            WHERE (%s::int IS NULL OR j.run_id = %s)
              AND (NOT %s OR j.resolved_at IS NULL)
              AND (%s::text IS NULL OR COALESCE(j.task, 'judge') = %s)
            ORDER BY j.id
            """,
            (run_id, run_id, bool(unresolved_only), task, task),
            dict_rows=True,
        )
        for row in rows:
            for column in ("worst_case_usd", "estimated_usd", "actual_usd"):
                row[column] = float(row[column])
            row["open_requests"] = int(row["open_requests"])
            row.setdefault("estimated_tokens", None)
            row.setdefault("key_fp", None)
            row["task"] = row.get("task") or "judge"
            row["model"] = row.get("model") or row["judge_model"]
        return rows

    def get_wz_batch_requests(
        self, job_id: int, unresolved_only: bool = True
    ) -> list[dict]:
        """Return a batch job's requests.

        Args:
            job_id: The job.
            unresolved_only: Only requests without a stored outcome.

        Returns:
            Dicts with ``website``, ``request_key``, ``is_primary``,
            ``content_hash``, ``language``, ``score_margin``, ``candidates``
            (``[(code, cosine), ...]``), ``outcome`` and ``resolved_at``,
            grouped by key with the primary website first.
        """
        rows = self._wz_read(
            """
            SELECT website, request_key, is_primary, content_hash, language,
                   score_margin, candidates, outcome, resolved_at
            FROM wz_batch_requests
            WHERE job_id = %s AND (NOT %s OR resolved_at IS NULL)
            ORDER BY request_key, is_primary DESC, website
            """,
            (job_id, bool(unresolved_only)),
            dict_rows=True,
        )
        for row in rows:
            row["candidates"] = [(str(code), float(score))
                                 for code, score in row["candidates"]]
        return rows

    def get_wz_open_batch_websites(
        self, run_id: int, task: str = "judge"
    ) -> dict[str, str]:
        """Websites of a run whose batch request has no outcome yet.

        The queue (:meth:`get_wz_docs_to_classify`) does not know about
        batch jobs; the batch layer leaves these websites out of it, so a
        resume never submits a document that is still in flight.

        Args:
            run_id: The run.
            task: Whose open requests: ``judge`` (the default, so an open
                contacts request never keeps a site from being classified)
                or ``contacts``.

        Returns:
            ``{website: content_hash}`` of the open requests.
        """
        rows = self._wz_read(
            """
            SELECT q.website, q.content_hash
            FROM wz_batch_requests q
            JOIN wz_batch_jobs j ON j.id = q.job_id
            WHERE j.run_id = %s AND q.resolved_at IS NULL
              AND COALESCE(j.task, 'judge') = %s
            """,
            (run_id, task),
        )
        return {website: content_hash for website, content_hash in rows}

    def count_wz_server_releases(
        self, run_id: int, websites: list[str], task: str = "judge"
    ) -> dict[str, int]:
        """How often a run's batch results sent these websites back unattempted.

        Counts released requests of jobs that delivered results: there the
        only release is a result line that failed with a 5xx. Releases of
        cancelled, refused or abandoned jobs are not counted.

        Args:
            run_id: The run.
            websites: The websites to count.
            task: Count releases of this task's jobs only.

        Returns:
            ``{website: count}``; websites never released are left out.
        """
        if not websites:
            return {}
        rows = self._wz_read(
            """
            SELECT q.website, COUNT(*)
            FROM wz_batch_requests q
            JOIN wz_batch_jobs j ON j.id = q.job_id
            WHERE j.run_id = %s AND q.website = ANY(%s)
              AND q.outcome = 'released'
              AND j.state IN ('JOB_STATE_SUCCEEDED',
                              'JOB_STATE_PARTIALLY_SUCCEEDED')
              AND COALESCE(j.task, 'judge') = %s
            GROUP BY q.website
            """,
            (run_id, list(websites), task),
        )
        return {website: int(count) for website, count in rows}

    def store_wz_batch_results(
        self: WzStore, job_id: int, run_id: int, items: list[dict]
    ) -> set[str]:
        """Resolve batch requests exactly once: claim, store and count.

        One transaction under the pointer lock. Only requests still open are
        claimed; their verdicts are stored as :meth:`store_wz_results` would
        store them (an error on a newer document of a site with a verdict
        becomes a pending try), and their usage is added to the run and the
        job. A second poll of the same results, a crash half way through, or
        two PCs polling at once therefore never store or count a line twice.

        Args:
            job_id: The batch job.
            run_id: Its run.
            items: Dicts with ``website``, ``outcome`` (one of
                :attr:`WZ_BATCH_OUTCOMES`), ``result`` (a
                :meth:`store_wz_results` dict for that website, or None for
                ``released``) and optionally ``usage`` (run counter
                increments as :meth:`add_wz_run_usage` takes them).

        Returns:
            The websites this call resolved; empty when all of them were
            resolved already.

        Raises:
            ValueError: An item is malformed (nothing is written), or the run
                does not exist.
            WZBusyError: A lock wait ran out; nothing was written, retry.
        """
        websites: list[str] = []
        outcomes: list[str] = []
        results: list[dict] = []
        usage_by_site: dict[str, dict] = {}
        for item in items:
            website = item.get("website")
            outcome = item.get("outcome")
            result = item.get("result")
            if (not isinstance(website, str) or not website
                    or website in usage_by_site):
                raise ValueError(
                    f"WZ batch item with a missing or repeated website: {website!r}"
                )
            if outcome not in self.WZ_BATCH_OUTCOMES:
                raise ValueError(f"{website}: outcome {outcome!r} is not one of "
                                 f"{self.WZ_BATCH_OUTCOMES}")
            if (result is None) != (outcome == "released"):
                raise ValueError(f"{website}: only a released request has no result")
            if result is not None:
                if result.get("website") != website or result.get("outcome") != outcome:
                    raise ValueError(f"{website}: the result belongs to another "
                                     f"website or outcome")
                results.append(result)
            usage = dict(item.get("usage") or {})
            self._wz_check_usage(usage)
            usage_by_site[website] = usage
            websites.append(website)
            outcomes.append(outcome)
        rows = self._wz_validate_results(results)
        if not websites:
            return set()
        with self._wz_transaction(pointer_lock=True) as cursor:
            claimed = self._wz_claim_requests(cursor, job_id, websites, outcomes)
            if not claimed:
                return claimed
            self._wz_store_rows(
                cursor, run_id, [row for row in rows if row["website"] in claimed]
            )
            total = self._wz_sum_usage(claimed, usage_by_site)
            self._wz_add_usage(cursor, run_id, total)
            self._wz_add_job_usage(
                cursor, job_id, total.get("cost_usd", 0),
                total.get("prompt_tokens", 0), total.get("output_tokens", 0),
                total.get("thinking_tokens", 0), total.get("cached_tokens", 0))
            return claimed

    @staticmethod
    def _wz_claim_requests(cursor, job_id: int, websites: list[str],
                           outcomes: list[str]) -> set[str]:
        """Resolve a job's still-open requests, exactly once.

        Returns:
            The websites this call resolved; a second call claims nothing.
        """
        cursor.execute(
            """
            UPDATE wz_batch_requests q
            SET resolved_at = NOW(), outcome = v.outcome
            FROM unnest(%s::text[], %s::text[]) AS v(website, outcome)
            WHERE q.job_id = %s AND q.website = v.website
              AND q.resolved_at IS NULL
            RETURNING q.website
            """,
            (websites, outcomes, job_id),
        )
        return {website for (website,) in cursor.fetchall()}

    @staticmethod
    def _wz_sum_usage(claimed: set[str], usage_by_site: dict[str, dict]) -> dict:
        """The usage of the claimed websites, summed column by column."""
        total: dict = {}
        for website in claimed:
            for column, value in usage_by_site[website].items():
                total[column] = total.get(column, 0) + value
        return total

    @staticmethod
    def _wz_add_job_usage(cursor, job_id: int, cost_usd: float, prompt: int,
                          output: int, thinking: int = 0, cached: int = 0) -> None:
        """Add what a job's collected lines cost to the job's own counters."""
        cursor.execute(
            """
            UPDATE wz_batch_jobs SET
                actual_usd      = actual_usd + %s,
                prompt_tokens   = prompt_tokens + %s,
                output_tokens   = output_tokens + %s,
                thinking_tokens = thinking_tokens + %s,
                cached_tokens   = cached_tokens + %s,
                updated_at      = NOW()
            WHERE id = %s
            """,
            (round(float(cost_usd), 5), int(prompt), int(output), int(thinking),
             int(cached), job_id),
        )

    def resolve_wz_batch_job(self, job_id: int) -> bool:
        """Mark a job resolved once none of its requests is open.

        Args:
            job_id: The job.

        Returns:
            Whether the job is resolved now (also when it was before).

        Raises:
            ValueError: The job does not exist.
        """
        with self._wz_transaction() as cursor:
            cursor.execute(
                """
                UPDATE wz_batch_jobs j SET resolved_at = NOW(), updated_at = NOW()
                WHERE j.id = %s AND j.resolved_at IS NULL
                  AND NOT EXISTS (SELECT 1 FROM wz_batch_requests q
                                  WHERE q.job_id = j.id
                                    AND q.resolved_at IS NULL)
                """,
                (job_id,),
            )
            cursor.execute(
                "SELECT resolved_at IS NOT NULL FROM wz_batch_jobs WHERE id = %s",
                (job_id,),
            )
            row = cursor.fetchone()
            if row is None:
                raise ValueError(f"WZ batch job {job_id} does not exist")
            return bool(row[0])
