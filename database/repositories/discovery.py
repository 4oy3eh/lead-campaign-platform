"""AI market research (discovery): runs, their candidates and the review.

A run (``discovery_runs``) asks a model for suppliers of a product; every
candidate it returned, accepted or not, is a ``discovery_candidates`` row. An
accepted candidate becomes a ``companies`` row tagged
``source = 'discovery:<slug>'`` (or links to the company that already has
its domain); the review can drop such a row again while nothing references it.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Optional

from psycopg2.extras import RealDictCursor

if TYPE_CHECKING:
    from database.connection import Database

logger = logging.getLogger(__name__)


class DiscoveryRepository:
    """Discovery runs, candidates and the companies they created (``db.discovery``)."""

    def __init__(self, db: Database) -> None:
        """Bind to a database.

        Args:
            db: The connection owner; ``db.connection`` is read on every call.
        """
        self._db = db

    def create_discovery_run(
        self,
        query: str,
        source_tag: str,
        requested_count: int,
        model: str,
        profile_id: Optional[str] = None,
        refined_query: Optional[str] = None,
    ) -> int:
        """Insert a discovery run in state ``running`` and return its ID.

        Args:
            query: Raw product query as typed by the user.
            source_tag: Value written to ``companies.source`` (``discovery:<slug>``).
            requested_count: X — how many suppliers the user asked for.
            model: LLM model identifier used for the run.
            profile_id: Active profile UUID, for bookkeeping only.
            refined_query: Query after the refinement step, when it ran.

        Returns:
            New run ID, or 0 on failure.
        """
        cursor = self._db.connection.cursor()
        try:
            cursor.execute(
                """
                INSERT INTO discovery_runs
                    (profile_id, query, refined_query, source_tag,
                     requested_count, model)
                VALUES (%s, %s, %s, %s, %s, %s)
                RETURNING id
                """,
                (profile_id, query, refined_query, source_tag,
                 int(requested_count), model),
            )
            run_id = cursor.fetchone()[0]
            self._db.connection.commit()
            return int(run_id)
        except Exception as exc:
            logger.error(f"create_discovery_run failed: {exc}")
            try:
                self._db.connection.rollback()
            except Exception:
                pass
            return 0
        finally:
            cursor.close()

    def finish_discovery_run(self, run_id: int, status: str, stats: dict) -> None:
        """Stamp a run as finished and store its final counters.

        Args:
            run_id: Run to update.
            status: ``'done'``, ``'failed'`` or ``'stopped'``.
            stats: Counter dict; recognised keys are ``refined_query``,
                ``candidates_returned``, ``saved_count``, ``existing_count``,
                ``rejected_count``, ``tokens_in``, ``tokens_out``,
                ``llm_calls`` and ``error_message``.
        """
        cursor = self._db.connection.cursor()
        try:
            cursor.execute(
                """
                UPDATE discovery_runs SET
                    status              = %s,
                    refined_query       = COALESCE(%s, refined_query),
                    candidates_returned = %s,
                    saved_count         = %s,
                    existing_count      = %s,
                    rejected_count      = %s,
                    tokens_in           = %s,
                    tokens_out          = %s,
                    llm_calls           = %s,
                    error_message       = %s,
                    completed_at        = NOW()
                WHERE id = %s
                """,
                (
                    status,
                    stats.get("refined_query"),
                    int(stats.get("candidates_returned", 0)),
                    int(stats.get("saved_count", 0)),
                    int(stats.get("existing_count", 0)),
                    int(stats.get("rejected_count", 0)),
                    int(stats.get("tokens_in", 0)),
                    int(stats.get("tokens_out", 0)),
                    int(stats.get("llm_calls", 0)),
                    stats.get("error_message"),
                    int(run_id),
                ),
            )
            self._db.connection.commit()
        except Exception as exc:
            logger.error(f"finish_discovery_run failed: {exc}")
            try:
                self._db.connection.rollback()
            except Exception:
                pass
        finally:
            cursor.close()

    def get_discovery_runs(self, limit: int = 50) -> list[dict]:
        """Return the most recent discovery runs, newest first.

        Args:
            limit: Max rows to return.

        Returns:
            List of run dicts; empty on error.
        """
        cursor = self._db.connection.cursor(cursor_factory=RealDictCursor)
        try:
            cursor.execute(
                "SELECT * FROM discovery_runs ORDER BY id DESC LIMIT %s",
                (int(limit),),
            )
            return [dict(row) for row in cursor.fetchall()]
        except Exception as exc:
            logger.error(f"get_discovery_runs failed: {exc}")
            return []
        finally:
            cursor.close()

    def insert_discovery_company(self, name: str, website: str, source_tag: str) -> int:
        """Insert a freshly discovered company and return its new ID.

        Only the three fields discovery actually knows are written; everything
        else is left for the enrichment pipeline to fill in.

        Args:
            name: Company name as returned by the model.
            website: Canonical homepage URL.
            source_tag: ``companies.source`` value (``discovery:<slug>``).

        Returns:
            New company ID, or 0 on failure.
        """
        cursor = self._db.connection.cursor()
        try:
            cursor.execute(
                "INSERT INTO companies (name, website, source) "
                "VALUES (%s, %s, %s) RETURNING id",
                (name, website, source_tag),
            )
            company_id = cursor.fetchone()[0]
            self._db.connection.commit()
            return int(company_id)
        except Exception as exc:
            logger.error(f"insert_discovery_company failed for {website}: {exc}")
            try:
                self._db.connection.rollback()
            except Exception:
                pass
            return 0
        finally:
            cursor.close()

    def save_discovery_candidate(self, run_id: int, candidate: dict) -> int:
        """Persist one candidate row for a run.

        Args:
            run_id: Owning run.
            candidate: Dict with keys ``name``, ``url``, ``domain``, ``status``
                and optionally ``company_id``, ``reject_reason``,
                ``http_status``, ``final_url``.

        Returns:
            New candidate ID, or 0 on failure / duplicate domain in this run.
        """
        cursor = self._db.connection.cursor()
        try:
            cursor.execute(
                """
                INSERT INTO discovery_candidates
                    (run_id, company_id, name, url, domain, status,
                     reject_reason, http_status, final_url)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (run_id, domain) DO NOTHING
                RETURNING id
                """,
                (
                    int(run_id),
                    candidate.get("company_id"),
                    candidate.get("name", ""),
                    candidate.get("url"),
                    candidate.get("domain", ""),
                    candidate.get("status", "saved"),
                    candidate.get("reject_reason"),
                    candidate.get("http_status"),
                    candidate.get("final_url"),
                ),
            )
            row = cursor.fetchone()
            self._db.connection.commit()
            return int(row[0]) if row else 0
        except Exception as exc:
            logger.error(f"save_discovery_candidate failed: {exc}")
            try:
                self._db.connection.rollback()
            except Exception:
                pass
            return 0
        finally:
            cursor.close()

    def get_discovery_candidates(self, run_id: int) -> list[dict]:
        """Return a run's candidates joined with their current company data.

        The enrichment columns come straight from ``companies``, so the review
        table always shows the post-enrichment state.

        Args:
            run_id: Run to read.

        Returns:
            List of dicts (candidate fields + ``company_name``, ``email``,
            ``ceo_name``, ``industry_ai_category``, ``form_status``,
            ``junk_website``); empty on error.

            ``company_name`` is the name stored in ``companies`` and can differ
            from the candidate's ``name``: when discovery matches a domain the
            database already holds, it links to that row rather than inserting
            a duplicate, and that row's name is what a campaign will actually
            use. The review table shows both.
        """
        cursor = self._db.connection.cursor(cursor_factory=RealDictCursor)
        try:
            # Contact-form results live in the contact_forms table with a
            # status of 'ready' / 'captcha'; companies.contact_form_found is a
            # legacy column the unified enricher never writes, so reading it
            # would show every row as form-less.
            cursor.execute(
                """
                SELECT dc.id, dc.run_id, dc.company_id, dc.name, dc.url,
                       dc.domain, dc.status, dc.approved, dc.reject_reason,
                       dc.http_status, dc.final_url,
                       c.name AS company_name,
                       c.email, c.ceo_name, c.industry_ai_category,
                       c.junk_website, cf.status AS form_status
                FROM discovery_candidates dc
                LEFT JOIN companies c ON c.id = dc.company_id
                LEFT JOIN contact_forms cf ON cf.company_id = dc.company_id
                WHERE dc.run_id = %s
                ORDER BY dc.id
                """,
                (int(run_id),),
            )
            return [dict(row) for row in cursor.fetchall()]
        except Exception as exc:
            logger.error(f"get_discovery_candidates failed: {exc}")
            try:
                self._db.connection.rollback()
            except Exception:
                pass
            return []
        finally:
            cursor.close()

    def set_discovery_candidates_approved(
        self, candidate_ids: list[int], approved: bool
    ) -> int:
        """Toggle the review flag on a set of candidates.

        Args:
            candidate_ids: Rows to update.
            approved: New value for ``discovery_candidates.approved``.

        Returns:
            Number of rows updated; 0 on error.
        """
        if not candidate_ids:
            return 0
        cursor = self._db.connection.cursor()
        try:
            cursor.execute(
                "UPDATE discovery_candidates SET approved = %s WHERE id = ANY(%s)",
                (bool(approved), [int(i) for i in candidate_ids]),
            )
            updated = cursor.rowcount
            self._db.connection.commit()
            return updated
        except Exception as exc:
            logger.error(f"set_discovery_candidates_approved failed: {exc}")
            try:
                self._db.connection.rollback()
            except Exception:
                pass
            return 0
        finally:
            cursor.close()

    def delete_discovery_company(self, candidate_id: int) -> str:
        """Delete the ``companies`` row a discovery candidate created.

        Refuses when the row was not created by discovery (its ``source`` no
        longer carries the run's tag) or when any tracking table already
        references it — a company that was contacted must never vanish.

        Args:
            candidate_id: Candidate whose company row should be removed.

        Returns:
            ``'deleted'``, ``'kept'`` (referenced or not discovery-owned), or
            ``'error'``.
        """
        cursor = self._db.connection.cursor()
        try:
            cursor.execute(
                """
                SELECT dc.company_id, c.source, dr.source_tag
                FROM discovery_candidates dc
                JOIN discovery_runs dr ON dr.id = dc.run_id
                LEFT JOIN companies c ON c.id = dc.company_id
                WHERE dc.id = %s
                """,
                (int(candidate_id),),
            )
            row = cursor.fetchone()
            if row is None or row[0] is None:
                return "kept"
            company_id, source, source_tag = int(row[0]), row[1], row[2]

            if source != source_tag:
                logger.info(
                    f"delete_discovery_company: company {company_id} has source "
                    f"'{source}' (not '{source_tag}') — keeping the row"
                )
                return "kept"

            if self._company_has_tracking_rows(cursor, company_id):
                logger.info(
                    f"delete_discovery_company: company {company_id} already has "
                    f"send history — keeping the row"
                )
                return "kept"

            cursor.execute("DELETE FROM contact_forms WHERE company_id = %s", (company_id,))
            cursor.execute("DELETE FROM companies WHERE id = %s", (company_id,))
            cursor.execute(
                "UPDATE discovery_candidates "
                "SET company_id = NULL, approved = FALSE, status = 'deleted' "
                "WHERE id = %s",
                (int(candidate_id),),
            )
            self._db.connection.commit()
            return "deleted"
        except Exception as exc:
            logger.error(f"delete_discovery_company failed: {exc}")
            try:
                self._db.connection.rollback()
            except Exception:
                pass
            return "error"
        finally:
            cursor.close()

    def _company_has_tracking_rows(self, cursor, company_id: int) -> bool:
        """Return True if any sent table references *company_id*.

        Covers the per-profile tables plus the legacy base tables. Only tables
        that actually exist are queried — a missing-relation error would abort
        the surrounding transaction.

        Args:
            cursor: Open cursor on the current connection.
            company_id: Company to check.
        """
        candidates = set(
            self._db.profile_tables.get_all_profile_table_names("emails_sent")
            + self._db.profile_tables.get_all_profile_table_names("contact_forms_sent")
            + ["emails_sent", "contact_forms_sent"]
        )
        cursor.execute(
            "SELECT tablename FROM pg_catalog.pg_tables "
            "WHERE schemaname = 'public' AND tablename = ANY(%s)",
            (sorted(candidates),),
        )
        for (table,) in cursor.fetchall():
            cursor.execute(
                f'SELECT 1 FROM "{table}" WHERE company_id = %s LIMIT 1',
                (company_id,),
            )
            if cursor.fetchone():
                return True
        return False
