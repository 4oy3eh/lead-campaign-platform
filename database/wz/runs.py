"""WZ 2025 runs and results: verdicts, run bookkeeping, current pointers, reports.
"""

from __future__ import annotations


from database.wz.base import WzStoreBase


class WzRunsResults(WzStoreBase):
    """Verdict storage, runs and their usage, publishing and the current pointers."""

    def _wz_validate_results(self, results: list[dict]) -> list[dict]:
        """Check a batch for :meth:`store_wz_results` before touching the DB.

        Args:
            results: The caller's result dicts.

        Returns:
            Normalised copies with every optional field filled in.

        Raises:
            ValueError: A field is unknown, missing or inconsistent, or a
                website appears twice in the batch.
        """
        rows: list[dict] = []
        seen: set[str] = set()
        for result in results:
            unknown = set(result) - self._WZ_RESULT_KEYS
            if unknown:
                raise ValueError(f"unknown WZ result field(s) {sorted(unknown)}")
            website = result.get("website")
            if not isinstance(website, str) or not website:
                raise ValueError("a WZ result needs a website")
            if website in seen:
                raise ValueError(f"website {website!r} appears twice in one batch")
            seen.add(website)
            if not isinstance(result.get("content_hash"), str):
                raise ValueError(f"{website}: content_hash must be a string")
            outcome = result.get("outcome")
            if outcome not in self.WZ_OUTCOMES:
                raise ValueError(f"{website}: outcome {outcome!r} is not one of "
                                 f"{self.WZ_OUTCOMES}")
            codes = []
            for code in result.get("codes") or ():
                unknown = set(code) - self._WZ_CODE_KEYS
                if unknown:
                    raise ValueError(
                        f"{website}: unknown code field(s) {sorted(unknown)}"
                    )
                if not isinstance(code.get("code"), str) or not code["code"]:
                    raise ValueError(f"{website}: a code needs a 'code' value")
                codes.append({key: code.get(key) for key in self._WZ_CODE_KEYS})
            if outcome == "coded" and not 1 <= len(codes) <= self.WZ_MAX_CODES:
                raise ValueError(f"{website}: a coded result carries 1 to "
                                 f"{self.WZ_MAX_CODES} codes, not {len(codes)}")
            if outcome != "coded" and codes:
                raise ValueError(f"{website}: a {outcome!r} result has no codes")
            if len({code["code"] for code in codes}) != len(codes):
                raise ValueError(f"{website}: the same code appears twice")
            rows.append({
                "website": website,
                "content_hash": result["content_hash"],
                "outcome": outcome,
                "language": result.get("language") or "",
                "language_mismatch": bool(result.get("language_mismatch")),
                "score_margin": result.get("score_margin"),
                "evidence": result.get("evidence"),
                "reasoning": result.get("reasoning"),
                "error": result.get("error"),
                "prompt_tokens": int(result.get("prompt_tokens") or 0),
                "output_tokens": int(result.get("output_tokens") or 0),
                "thinking_tokens": int(result.get("thinking_tokens") or 0),
                "codes": codes,
            })
        return rows

    def store_wz_results(self, run_id: int, results: list[dict]) -> int:
        """Store a batch of verdicts for one run, in ONE transaction.

        Per website: the result row is upserted, the run's codes for that
        site are replaced, and when the run is published and newer than the
        site's current verdict, ``wz_site_current`` moves to it. An
        ``error`` never overwrites a coded or refused verdict of the same
        run: a transient failure must not destroy a good answer.
        ``attempts`` counts tries on the same document and restarts at 1
        when ``content_hash`` changes.

        An error on a NEWER document of a site that has such a verdict is
        recorded in ``pending_hash`` / ``pending_attempts`` /
        ``pending_error`` instead, leaving the verdict, its codes and the
        pointer untouched; the queue then stops after ``max_attempts`` tries
        on that document. An error on the verdict's own document is ignored.
        Any verdict or error that replaces the row clears the pending fields.

        Args:
            run_id: The run the verdicts belong to.
            results: Dicts with ``website``, ``content_hash``, ``outcome``
                (``coded`` / ``refused`` / ``error``) and optionally
                ``language``, ``language_mismatch``, ``score_margin``,
                ``evidence``, ``reasoning``, ``error``, ``prompt_tokens``,
                ``output_tokens``, ``thinking_tokens`` and ``codes``: for
                ``coded`` one to three dicts in rank order (rank 1 = primary)
                with ``code`` and optionally ``confidence``,
                ``self_confidence`` and ``retriever_rank``.

        Returns:
            How many results were recorded: rows written plus errors kept as
            pending tries. An error on a document the run already holds a
            verdict for is not counted.

        Raises:
            ValueError: A result is malformed (nothing is written), or the
                run does not exist.
            WZBusyError: Another writer held the pointer lock for longer than
                :attr:`WZ_LOCK_TIMEOUT`; nothing was written, retry later.
        """
        rows = self._wz_validate_results(results)
        if not rows:
            return 0
        with self._wz_transaction(pointer_lock=True) as cursor:
            stored, pending = self._wz_store_rows(cursor, run_id, rows)
            return len(stored) + len(pending)

    def _wz_store_rows(
        self, cursor, run_id: int, rows: list[dict]
    ) -> tuple[set[str], set[str]]:
        """Write validated verdicts inside the caller's transaction.

        The body of :meth:`store_wz_results`, shared with
        :meth:`store_wz_batch_results`, which must claim batch requests in
        the same transaction. The caller holds the pointer lock.

        Args:
            cursor: Cursor of the running transaction.
            run_id: The run the verdicts belong to.
            rows: Output of :meth:`_wz_validate_results`.

        Returns:
            ``(written, pending)``: the websites whose result row was
            written, and the websites whose error was kept as a pending try
            on a newer document.

        Raises:
            ValueError: The run does not exist.
        """
        from psycopg2.extras import execute_values

        if not rows:
            return set(), set()
        cursor.execute("SELECT published FROM wz_runs WHERE id = %s", (run_id,))
        run = cursor.fetchone()
        if run is None:
            raise ValueError(f"WZ run {run_id} does not exist")
        written = execute_values(
            cursor,
            """
            INSERT INTO wz_site_results AS r (
                website, run_id, content_hash, outcome, language,
                language_mismatch, score_margin, evidence, reasoning,
                error, prompt_tokens, output_tokens, thinking_tokens
            ) VALUES %s
            ON CONFLICT (website, run_id) DO UPDATE SET
                attempts = CASE WHEN r.content_hash = EXCLUDED.content_hash
                                THEN LEAST(r.attempts + 1, 32767)
                                ELSE 1 END,
                content_hash      = EXCLUDED.content_hash,
                outcome           = EXCLUDED.outcome,
                language          = EXCLUDED.language,
                language_mismatch = EXCLUDED.language_mismatch,
                score_margin      = EXCLUDED.score_margin,
                evidence          = EXCLUDED.evidence,
                reasoning         = EXCLUDED.reasoning,
                error             = EXCLUDED.error,
                prompt_tokens     = EXCLUDED.prompt_tokens,
                output_tokens     = EXCLUDED.output_tokens,
                thinking_tokens   = EXCLUDED.thinking_tokens,
                -- Contacts belong to the document: kept when it is the
                -- same, dropped when the verdict is for a newer one.
                contacts          = CASE WHEN r.content_hash = EXCLUDED.content_hash
                                         THEN r.contacts END,
                pending_hash      = NULL,
                pending_attempts  = 0,
                pending_error     = NULL,
                classified_at     = NOW()
            WHERE NOT (EXCLUDED.outcome = 'error'
                       AND r.outcome IN ('coded', 'refused'))
            RETURNING r.website
            """,
            [
                (row["website"], run_id, row["content_hash"],
                 row["outcome"], row["language"], row["language_mismatch"],
                 row["score_margin"], row["evidence"], row["reasoning"],
                 row["error"], row["prompt_tokens"], row["output_tokens"],
                 row["thinking_tokens"])
                for row in rows
            ],
            fetch=True,
        )
        stored = {website for (website,) in written}
        # Errors the upsert skipped because the site holds a verdict: if
        # they concern a newer document, count them as pending tries.
        skipped_errors = [
            (row["website"], run_id, row["content_hash"], row["error"])
            for row in rows
            if row["outcome"] == "error" and row["website"] not in stored
        ]
        pending: set[str] = set()
        if skipped_errors:
            recorded = execute_values(
                cursor,
                """
                UPDATE wz_site_results AS r SET
                    pending_attempts = CASE
                        WHEN r.pending_hash = v.content_hash
                        THEN LEAST(r.pending_attempts + 1, 32767)
                        ELSE 1 END,
                    pending_hash     = v.content_hash,
                    pending_error    = v.error
                FROM (VALUES %s) AS v(website, run_id, content_hash, error)
                WHERE r.website = v.website AND r.run_id = v.run_id
                  AND r.outcome IN ('coded', 'refused')
                  AND r.content_hash <> v.content_hash
                RETURNING r.website
                """,
                skipped_errors,
                template="(%s, %s::integer, %s::text, %s::text)",
                fetch=True,
            )
            pending = {website for (website,) in recorded}
        if not stored:
            return stored, pending
        sites = sorted(stored)
        cursor.execute(
            "DELETE FROM wz_site_codes WHERE run_id = %s AND website = ANY(%s)",
            (run_id, sites),
        )
        code_rows = [
            (row["website"], run_id, rank, code["code"], code["confidence"],
             code["self_confidence"], code["retriever_rank"])
            for row in rows if row["website"] in stored
            for rank, code in enumerate(row["codes"], start=1)
        ]
        if code_rows:
            execute_values(
                cursor,
                "INSERT INTO wz_site_codes (website, run_id, rank, code, "
                "confidence, self_confidence, retriever_rank) VALUES %s",
                code_rows,
            )
        if run[0]:
            cursor.execute(
                """
                INSERT INTO wz_site_current AS cur (website, run_id)
                SELECT r.website, r.run_id FROM wz_site_results r
                WHERE r.run_id = %s AND r.website = ANY(%s)
                  AND r.outcome IN ('coded', 'refused')
                ON CONFLICT (website) DO UPDATE SET run_id = EXCLUDED.run_id
                WHERE cur.run_id < EXCLUDED.run_id
                """,
                (run_id, sites),
            )
        return stored, pending

    def get_or_create_wz_run(
        self, config_key: str, fields: dict
    ) -> tuple[int, bool]:
        """Return the run of a classifier configuration, creating it if new.

        The same ``config_key`` always resumes the same run: resuming marks
        it ``running`` again and clears ``finished_at``. ``host`` and
        ``notes`` keep the values the run was created with.

        Args:
            config_key: sha256 over the configuration, computed by the batch
                layer.
            fields: ``classifier_version``, ``wz_version``, ``judge_model``,
                ``top_k``, ``prompt_sha256``, ``embedding_space_key``,
                ``index_sha256`` (required) and ``thinking_budget``,
                ``thinking_level``, ``temperature``, ``max_output_tokens``,
                ``execution_mode``, ``variant``, ``catalog_sha256``,
                ``host``, ``notes`` (optional).

        Returns:
            ``(run_id, created)``.

        Raises:
            ValueError: A required field is missing, a field is unknown, or
                the key already belongs to a run with different settings,
                which means the key was computed from the wrong fields.
        """
        if not isinstance(config_key, str) or not config_key:
            raise ValueError("config_key must be a non-empty string")
        unknown = set(fields) - set(self._WZ_RUN_REQUIRED) - set(self._WZ_RUN_OPTIONAL)
        if unknown:
            raise ValueError(f"unknown WZ run field(s) {sorted(unknown)}")
        missing = [key for key in self._WZ_RUN_REQUIRED
                   if fields.get(key) in (None, "")]
        if missing:
            raise ValueError(f"WZ run field(s) missing: {missing}")
        values = {**self._WZ_RUN_OPTIONAL, **fields}
        columns = self._WZ_RUN_REQUIRED + tuple(self._WZ_RUN_OPTIONAL)
        with self._wz_transaction() as cursor:
            cursor.execute(
                f"INSERT INTO wz_runs (config_key, {', '.join(columns)}) "
                f"VALUES (%s{', %s' * len(columns)}) "
                "ON CONFLICT (config_key) DO NOTHING RETURNING id",
                (config_key, *(values[column] for column in columns)),
            )
            created = cursor.fetchone()
            if created is not None:
                return int(created[0]), True
            cursor.execute(
                f"SELECT id, {', '.join(self._WZ_RUN_SETTINGS)} FROM wz_runs "
                "WHERE config_key = %s FOR UPDATE",
                (config_key,),
            )
            existing = cursor.fetchone()
            if existing is None:
                raise ValueError(
                    "the WZ run of this config_key was deleted concurrently"
                )
            run_id = int(existing[0])
            differing = []
            for column, stored in zip(self._WZ_RUN_SETTINGS, existing[1:]):
                wanted = values[column]
                if column == "temperature":
                    same = abs(float(stored) - float(wanted)) < 1e-6
                elif column in ("thinking_budget", "top_k", "max_output_tokens"):
                    same = int(stored) == int(wanted)
                else:
                    same = str(stored) == str(wanted)
                if not same:
                    differing.append(column)
            if differing:
                raise ValueError(
                    f"config_key belongs to WZ run {run_id}, whose settings "
                    f"differ in {differing}"
                )
            cursor.execute(
                "UPDATE wz_runs SET status = 'running', finished_at = NULL, "
                "updated_at = NOW() WHERE id = %s",
                (run_id,),
            )
            return run_id, False

    def add_wz_run_usage(self, run_id: int, delta: dict) -> None:
        """Add work and cost to a run's counters.

        Args:
            run_id: The run.
            delta: Increments for any of ``sites_coded``, ``sites_refused``,
                ``sites_failed``, ``sites_reused``, ``prompt_tokens``,
                ``output_tokens``, ``thinking_tokens``, ``cached_tokens``,
                ``embed_chars`` and ``cost_usd``. ``cost_usd`` is stored with
                five decimals, so add it per batch rather than per call.

        Raises:
            ValueError: A key is unknown, or the run does not exist.
        """
        self._wz_check_usage(delta)
        if not any(delta.values()):
            return
        with self._wz_transaction() as cursor:
            self._wz_add_usage(cursor, run_id, delta)

    def _wz_check_usage(self, delta: dict) -> None:
        """Refuse a usage delta that names an unknown counter.

        Args:
            delta: Counter increments.

        Raises:
            ValueError: A key is not one of :attr:`_WZ_USAGE_COLUMNS`.
        """
        unknown = set(delta) - set(self._WZ_USAGE_COLUMNS)
        if unknown:
            raise ValueError(f"unknown WZ usage counter(s) {sorted(unknown)}")

    def _wz_add_usage(self, cursor, run_id: int, delta: dict) -> None:
        """Increment a run's counters inside the caller's transaction.

        Args:
            cursor: Cursor of the running transaction.
            run_id: The run.
            delta: Increments already checked by :meth:`_wz_check_usage`;
                zero values are skipped.

        Raises:
            ValueError: The run does not exist.
        """
        from decimal import Decimal

        items = [(column, value) for column, value in delta.items() if value]
        if not items:
            return
        # Columns added after a table existed are NULL there: COALESCE.
        assignments = ", ".join(f"{column} = COALESCE({column}, 0) + %s"
                                for column, _ in items)
        params = [Decimal(str(round(float(value), 5)))
                  if column.endswith("cost_usd") else int(value)
                  for column, value in items]
        cursor.execute(
            f"UPDATE wz_runs SET {assignments}, updated_at = NOW() "
            "WHERE id = %s",
            (*params, run_id),
        )
        if cursor.rowcount == 0:
            raise ValueError(f"WZ run {run_id} does not exist")

    def finish_wz_run(self, run_id: int, status: str) -> None:
        """Record how a run ended.

        Args:
            run_id: The run.
            status: One of :attr:`WZ_FINISH_STATUSES`.

        Raises:
            ValueError: The status is not a finishing status, or the run
                does not exist.
        """
        if status not in self.WZ_FINISH_STATUSES:
            raise ValueError(f"status {status!r} is not one of "
                             f"{self.WZ_FINISH_STATUSES}")
        with self._wz_transaction() as cursor:
            cursor.execute(
                "UPDATE wz_runs SET status = %s, finished_at = NOW(), "
                "updated_at = NOW() WHERE id = %s",
                (status, run_id),
            )
            if cursor.rowcount == 0:
                raise ValueError(f"WZ run {run_id} does not exist")

    def list_wz_runs(self) -> list[dict]:
        """Return every run, newest first.

        Returns:
            One dict per run with all ``wz_runs`` columns (``cost_usd`` as a
            float) plus ``current_sites``: how many websites' current
            verdict comes from that run.
        """
        rows = self._wz_read(
            """
            SELECT r.*, COALESCE(cur.sites, 0) AS current_sites
            FROM wz_runs r
            LEFT JOIN (SELECT run_id, count(*) AS sites
                       FROM wz_site_current GROUP BY run_id) cur
                   ON cur.run_id = r.id
            ORDER BY r.id DESC
            """,
            (),
            dict_rows=True,
        )
        for row in rows:
            row["cost_usd"] = float(row["cost_usd"])
            row["current_sites"] = int(row["current_sites"])
            row["contacts_cost_usd"] = float(row.get("contacts_cost_usd") or 0)
            for column in ("contacts_prompt_tokens", "contacts_output_tokens"):
                row[column] = int(row.get(column) or 0)
        return rows

    def _wz_new_affected_table(self, cursor) -> str:
        """Create the per-transaction temp table of websites to recompute.

        Args:
            cursor: Cursor of the running transaction.

        Returns:
            The table name, for :meth:`_wz_recompute`.
        """
        cursor.execute("DROP TABLE IF EXISTS pg_temp._wz_affected")
        cursor.execute(
            "CREATE TEMP TABLE _wz_affected (website TEXT PRIMARY KEY) "
            "ON COMMIT DROP"
        )
        return "_wz_affected"

    def _wz_recompute(self, cursor, affected_table: str | None = None) -> int:
        """Point each website at the newest published run's verdict.

        Coded and refused verdicts count, errors do not: an error is not an
        answer, while a newer refusal does replace an older code. "Newest"
        means the most recently created configuration, i.e. the highest run
        id: deterministic, and independent of publish order, so an older run
        republished never wins over a newer published one. A newer run's
        verdict on an older document of the site also beats an older run's
        verdict on the current one, until the newer run re-classifies the
        changed site (its queue picks it up). Runs inside the caller's
        transaction, which must hold the pointer lock.

        Args:
            cursor: Cursor of the running transaction.
            affected_table: Temp table of the websites to recompute, or None
                for every website.

        Returns:
            How many websites' pointer was added, moved or removed.
        """
        cursor.execute(self.wz_recompute_sql(affected_table))
        return int(cursor.fetchone()[0])

    @staticmethod
    def wz_recompute_sql(affected_table: str | None = None) -> str:
        """The statement :meth:`_wz_recompute` runs, as text.

        Public so that SQL written to apply elsewhere
        (``enrichment.wz_classifier.export``) moves pointers with exactly the
        logic this manager uses. Run it under the pointer lock.

        Args:
            affected_table: Name of a table with a ``website`` column holding
                the websites to recompute, or None for every website. A
                fixed identifier chosen by the caller, never user input.

        Returns:
            One statement that returns a single count: how many websites'
            pointer was added, moved or removed.
        """
        in_results = in_current = ""
        if affected_table is not None:
            in_results = f"AND r.website IN (SELECT website FROM {affected_table})"
            in_current = f"AND c.website IN (SELECT website FROM {affected_table})"
        return f"""
            WITH desired AS (
                SELECT DISTINCT ON (r.website) r.website, r.run_id
                FROM wz_site_results r
                JOIN wz_runs u ON u.id = r.run_id
                WHERE u.published AND r.outcome IN ('coded', 'refused')
                  {in_results}
                ORDER BY r.website, r.run_id DESC
            ), removed AS (
                DELETE FROM wz_site_current c
                WHERE NOT EXISTS (SELECT 1 FROM desired d
                                  WHERE d.website = c.website)
                  {in_current}
                RETURNING 1
            ), moved AS (
                INSERT INTO wz_site_current AS c (website, run_id)
                SELECT website, run_id FROM desired
                ON CONFLICT (website) DO UPDATE SET run_id = EXCLUDED.run_id
                WHERE c.run_id <> EXCLUDED.run_id
                RETURNING 1
            )
            SELECT (SELECT count(*) FROM removed) + (SELECT count(*) FROM moved)
        """

    def set_wz_run_published(self, run_id: int, published: bool) -> int:
        """Publish or unpublish a run and move the affected pointers.

        Publishing lets the run's verdicts become current wherever it is the
        newest published run; unpublishing sends those websites back to the
        next older published verdict, or to none.

        Args:
            run_id: The run.
            published: The new flag.

        Returns:
            How many websites' current verdict changed.

        Raises:
            ValueError: The run does not exist.
            WZBusyError: A lock wait ran out; nothing changed, retry.
        """
        with self._wz_transaction(pointer_lock=True) as cursor:
            cursor.execute(
                "UPDATE wz_runs SET published = %s, updated_at = NOW() "
                "WHERE id = %s",
                (bool(published), run_id),
            )
            if cursor.rowcount == 0:
                raise ValueError(f"WZ run {run_id} does not exist")
            table = self._wz_new_affected_table(cursor)
            if published:
                cursor.execute(
                    f"INSERT INTO {table} SELECT website FROM wz_site_results "
                    "WHERE run_id = %s AND outcome <> 'error'",
                    (run_id,),
                )
            else:
                cursor.execute(
                    f"INSERT INTO {table} SELECT website FROM wz_site_current "
                    "WHERE run_id = %s",
                    (run_id,),
                )
            return self._wz_recompute(cursor, table)

    def delete_wz_run(self, run_id: int) -> int:
        """Delete a run with all its results and codes.

        Websites whose current verdict came from the run fall back to the
        next older published verdict, or to none.

        Args:
            run_id: The run.

        Returns:
            How many site results were deleted; 0 when the run did not exist.

        Raises:
            WZBusyError: A lock wait ran out; nothing was deleted, retry.
        """
        with self._wz_transaction(pointer_lock=True) as cursor:
            table = self._wz_new_affected_table(cursor)
            cursor.execute(
                f"INSERT INTO {table} SELECT website FROM wz_site_current "
                "WHERE run_id = %s",
                (run_id,),
            )
            cursor.execute(
                "SELECT count(*) FROM wz_site_results WHERE run_id = %s",
                (run_id,),
            )
            deleted = int(cursor.fetchone()[0])
            cursor.execute("DELETE FROM wz_runs WHERE id = %s", (run_id,))
            if cursor.rowcount:
                self._wz_recompute(cursor, table)
            return deleted

    def recompute_wz_current(self, websites: list[str] | None = None) -> int:
        """Rebuild ``wz_site_current`` from the published runs.

        Publish, unpublish, delete and store keep the pointers right on their
        own; this repairs them after manual edits.

        Args:
            websites: Websites to recompute, or None for all of them.

        Returns:
            How many websites' current verdict changed.

        Raises:
            WZBusyError: A lock wait ran out; nothing changed, retry.
        """
        with self._wz_transaction(pointer_lock=True) as cursor:
            if websites is None:
                return self._wz_recompute(cursor)
            unique = [w for w in dict.fromkeys(websites) if w]
            if not unique:
                return 0
            table = self._wz_new_affected_table(cursor)
            cursor.execute(
                f"INSERT INTO {table} SELECT unnest(%s::text[])", (unique,)
            )
            return self._wz_recompute(cursor, table)

    def get_wz_measured_cost(
        self, judge_model: str, min_sites: int = 200,
        execution_mode: str | None = None,
    ) -> float | None:
        """Measured cost per verdict of earlier runs with this judge model.

        Args:
            judge_model: The judge model of the run being estimated.
            min_sites: Fewest coded plus refused sites the estimate must rest
                on.
            execution_mode: Only runs of this mode (``interactive`` or
                ``batch``), or None for all. The Batch API bills half the
                list price, so mixing the modes misstates both.

        Returns:
            USD per coded or refused site over every run of the model that
            recorded a cost (errors and reuse are paid for inside it), or
            None when fewer than *min_sites* verdicts back it.
        """
        rows = self._wz_read(
            """
            SELECT COALESCE(SUM(cost_usd), 0),
                   COALESCE(SUM(sites_coded + sites_refused), 0)
            FROM wz_runs WHERE judge_model = %s AND cost_usd > 0
              AND (%s::text IS NULL OR execution_mode = %s)
            """,
            (judge_model, execution_mode, execution_mode),
        )
        cost, verdicts = rows[0]
        if int(verdicts) <= 0 or int(verdicts) < min_sites:
            return None
        return float(cost) / int(verdicts)

    def compare_wz_runs(
        self, run_a: int, run_b: int
    ) -> list[tuple[str, str, str]]:
        """Pair two runs' primary codes on the same documents.

        Args:
            run_a: First run.
            run_b: Second run.

        Returns:
            ``(website, primary_a, primary_b)`` for every website both runs
            gave a verdict (coded or refused) for the same ``content_hash``,
            sorted by website; ``""`` stands for a refusal. Differences that
            come from changed content are left out on purpose.
        """
        rows = self._wz_read(
            """
            SELECT a.website, COALESCE(ka.code, ''), COALESCE(kb.code, '')
            FROM wz_site_results a
            JOIN wz_site_results b
              ON b.website = a.website AND b.run_id = %s
             AND b.content_hash = a.content_hash AND b.outcome <> 'error'
            LEFT JOIN wz_site_codes ka
              ON ka.website = a.website AND ka.run_id = a.run_id AND ka.rank = 1
            LEFT JOIN wz_site_codes kb
              ON kb.website = b.website AND kb.run_id = b.run_id AND kb.rank = 1
            WHERE a.run_id = %s AND a.outcome <> 'error'
            ORDER BY a.website
            """,
            (run_b, run_a),
        )
        return [(website, a, b) for website, a, b in rows]


    def get_wz_scope_website_parts(self, scope: str) -> dict[str, tuple[str, ...]]:
        """Return every website of a scope with the scope parts it belongs to.

        The batch layer draws stratified samples from this. It touches only
        ``companies``, so it works before any WZ table exists.

        Args:
            scope: A key of ``database.wz.scope.SCOPES``.

        Returns:
            ``{website: (part, ...)}`` with the parts in scope order; a
            website matched by several companies is in every part any of
            them matches.

        Raises:
            ValueError: *scope* is not a known scope name.
        """
        from database.wz.scope import scope_parts

        predicate = self._wz_scope_sql(scope)
        parts = [(name, sql.replace("%", "%%")) for name, sql in scope_parts(scope)]
        flags = ", ".join(
            f"bool_or({sql}) AS p{i}" for i, (_, sql) in enumerate(parts)
        )
        rows = self._wz_read(
            f"SELECT c.website, {flags} FROM companies c "
            f"WHERE {predicate} AND c.website IS NOT NULL AND c.website <> '' "
            "GROUP BY c.website",
            (),
        )
        names = [name for name, _ in parts]
        return {
            row[0]: tuple(name for name, flag in zip(names, row[1:]) if flag)
            for row in rows
        }

    def append_wz_run_notes(self, run_id: int, text: str) -> None:
        """Append one line to a run's notes.

        ``get_or_create_wz_run`` keeps the notes a run was created with; the
        batch layer appends one line per later invocation, so the notes are
        the run's history (sample size, seed, weights, mode).

        Args:
            run_id: The run.
            text: The line to append; a newline separates it from what is
                there. Empty text is ignored.

        Raises:
            ValueError: The run does not exist.
        """
        if not text:
            return
        with self._wz_transaction() as cursor:
            cursor.execute(
                "UPDATE wz_runs SET notes = CASE WHEN COALESCE(notes, '') = '' "
                "THEN %s ELSE notes || %s END, updated_at = NOW() WHERE id = %s",
                (text, "\n" + text, run_id),
            )
            if cursor.rowcount == 0:
                raise ValueError(f"WZ run {run_id} does not exist")

    def get_wz_site_overview(self, websites: list[str]) -> dict[str, dict]:
        """Company names and crawl state per website, for reports.

        Touches only ``companies`` and ``site_crawl_cache``, so it works
        before any WZ table exists.

        Args:
            websites: Websites to describe.

        Returns:
            ``{website: {...}}`` in input order with ``companies`` (distinct
            non-empty names, sorted), ``crawl_status`` (None when never
            crawled), ``fetched_at``, ``content_hash`` and ``signal_score``.
        """
        unique = [w for w in dict.fromkeys(websites) if w]
        overview: dict[str, dict] = {}
        for chunk in self._wz_chunks(unique, 5_000):
            rows = self._wz_read(
                """
                SELECT t.website,
                       COALESCE((SELECT array_agg(DISTINCT c.name::text
                                                  ORDER BY c.name::text)
                                 FROM companies c
                                 WHERE c.website = t.website
                                   AND c.name IS NOT NULL AND c.name <> ''),
                                ARRAY[]::text[]) AS companies,
                       s.status AS crawl_status, s.fetched_at, s.content_hash,
                       s.signal_score
                FROM unnest(%s::text[]) WITH ORDINALITY AS t(website, ord)
                LEFT JOIN site_crawl_cache s ON s.website = t.website
                ORDER BY t.ord
                """,
                (chunk,),
                dict_rows=True,
            )
            for row in rows:
                overview[row.pop("website")] = row
        return overview

    def get_wz_results(
        self, run_id: int | None = None, websites: list[str] | None = None
    ) -> list[dict]:
        """Return stored verdicts with their codes, for reports and exports.

        Args:
            run_id: Only this run's verdicts, or None for every run.
            websites: Only these websites, or None for all of them. At least
                one of the two filters must be given.

        Returns:
            Dicts with every ``wz_site_results`` column, the run's
            ``judge_model``, ``published``, ``execution_mode`` and
            ``variant``, ``is_current`` (the website's current verdict comes
            from this row) and ``codes`` (dicts with ``rank``, ``code``,
            ``confidence``, ``self_confidence``, ``retriever_rank`` in rank
            order), sorted by website, newest run first.

        Raises:
            ValueError: Neither filter was given.
        """
        if run_id is None and websites is None:
            raise ValueError("get_wz_results needs a run, websites, or both")
        sql = """
            SELECT r.website, r.run_id, r.content_hash, r.outcome, r.language,
                   r.language_mismatch, r.score_margin, r.evidence, r.reasoning,
                   r.error, r.attempts, r.prompt_tokens, r.output_tokens,
                   r.thinking_tokens, r.contacts, r.classified_at,
                   u.judge_model, u.published, u.execution_mode, u.variant,
                   EXISTS (SELECT 1 FROM wz_site_current cur
                           WHERE cur.website = r.website
                             AND cur.run_id = r.run_id) AS is_current,
                   COALESCE((SELECT json_agg(json_build_object(
                                 'rank', k.rank, 'code', k.code,
                                 'confidence', k.confidence,
                                 'self_confidence', k.self_confidence,
                                 'retriever_rank', k.retriever_rank)
                                 ORDER BY k.rank)
                             FROM wz_site_codes k
                             WHERE k.website = r.website
                               AND k.run_id = r.run_id), '[]'::json) AS codes
            FROM wz_site_results r
            JOIN wz_runs u ON u.id = r.run_id
            WHERE (%s::int IS NULL OR r.run_id = %s) {websites}
            ORDER BY r.website, r.run_id DESC
        """
        if websites is None:
            return self._wz_read(sql.format(websites=""), (run_id, run_id),
                                 dict_rows=True)
        results: list[dict] = []
        unique = [w for w in dict.fromkeys(websites) if w]
        for chunk in self._wz_chunks(unique, 5_000):
            results.extend(self._wz_read(
                sql.format(websites="AND r.website = ANY(%s)"),
                (run_id, run_id, chunk),
                dict_rows=True,
            ))
        results.sort(key=lambda row: (row["website"], -row["run_id"]))
        return results
