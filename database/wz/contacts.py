"""WZ 2025 contacts: the Impressum contacts read per verdict.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

from database.wz.base import WzStoreBase

if TYPE_CHECKING:
    # These methods use helpers of sibling mixins, so they run on the
    # composed store only (``self: WzStore``).
    from database.wz.store import WzStore


class WzContacts(WzStoreBase):
    """The contacts queue, stored contacts reads and their application."""

    #: The contacts stage's queue: a run's coded and refused verdicts whose
    #: crawled document still matches, without a successful read of that
    #: document, and below the attempt cap after failed reads.
    #: WHERE of the contacts queue over ``wz_site_results r`` joined to its
    #: current ``site_crawl_cache s`` document. Parameter: max_attempts.
    #: A website whose every company already has a CEO and an e-mail is not
    #: read: the read only fills empty fields, so it would pay for nothing
    #: but an address (almost always there) and the refresh of a stale OSM
    #: e-mail, which was judged not worth it (150,716 of 2.4M websites).
    _WZ_CONTACTS_QUEUE_WHERE = """
        WHERE r.outcome IN ('coded', 'refused')
          AND (r.contacts IS NULL
               OR r.contacts->>'content_hash' IS DISTINCT FROM r.content_hash
               OR (r.contacts->>'status' = 'error'
                   AND COALESCE((r.contacts->>'attempts')::int, 0) < %s))
          AND EXISTS (
              SELECT 1 FROM companies cf
              WHERE cf.website = r.website
                AND (COALESCE(NULLIF(NULLIF(cf.ceo_name, ''), 'unavailable'), '') = ''
                     OR COALESCE(cf.email, '') = ''))
    """
    _WZ_CONTACTS_QUEUE_SQL = """
        FROM unnest(%s::text[]) WITH ORDINALITY AS t(website, ord)
        JOIN wz_site_results r ON r.website = t.website AND r.run_id = %s
        JOIN site_crawl_cache s ON s.website = r.website
             AND COALESCE(s.content_hash, '') = r.content_hash
             AND s.status = 'ok'
    """ + _WZ_CONTACTS_QUEUE_WHERE

    def get_wz_contacts_queue(
        self, websites: list[str], run_id: int, max_attempts: int | None = None
    ) -> list[dict]:
        """The websites of *websites* the run's contacts stage still has to read.

        Args:
            websites: Candidates, in the order to work through them.
            run_id: The run.
            max_attempts: Failed reads of a document before it drops out;
                :attr:`WZ_CONTACTS_MAX_ATTEMPTS` when None.

        Returns:
            Dicts with ``website``, ``content_hash``, ``language`` and
            ``compact_doc`` (the crawled document, whose ``impressum`` the
            prompt shows), in the order of *websites*.
        """
        if not websites:
            return []
        cap = self.WZ_CONTACTS_MAX_ATTEMPTS if max_attempts is None else max_attempts
        return self._wz_read(
            "SELECT r.website, r.content_hash, r.language, s.compact_doc "
            + self._WZ_CONTACTS_QUEUE_SQL + " ORDER BY t.ord",
            (list(websites), run_id, cap),
            dict_rows=True,
        )

    def get_wz_contacts_queue_websites(
        self, websites: list[str], run_id: int, max_attempts: int | None = None
    ) -> list[str]:
        """Only the websites of :meth:`get_wz_contacts_queue`, for counting."""
        if not websites:
            return []
        cap = self.WZ_CONTACTS_MAX_ATTEMPTS if max_attempts is None else max_attempts
        rows = self._wz_read(
            "SELECT r.website " + self._WZ_CONTACTS_QUEUE_SQL + " ORDER BY t.ord",
            (list(websites), run_id, cap),
        )
        return [website for (website,) in rows]

    def _wz_validate_contacts(self, results: list[dict]) -> list[tuple]:
        """Check contacts results before anything is written.

        Each result has ``website``, ``content_hash``, ``outcome`` (``read``
        or ``error``) and ``contacts``, the JSON object to store.

        Returns:
            ``(website, content_hash, outcome, contacts JSON)`` tuples.

        Raises:
            ValueError: A field is missing or wrong, or a website appears
                twice.
        """
        rows, seen = [], set()
        for result in results:
            website = result.get("website")
            if not isinstance(website, str) or not website or website in seen:
                raise ValueError(f"contacts result with a missing or repeated "
                                 f"website: {website!r}")
            seen.add(website)
            if result.get("outcome") not in self.WZ_CONTACTS_OUTCOMES:
                raise ValueError(f"{website}: contacts outcome "
                                 f"{result.get('outcome')!r}")
            if not isinstance(result.get("content_hash"), str) or not isinstance(
                    result.get("contacts"), dict):
                raise ValueError(f"{website}: contacts need a content_hash and "
                                 f"a contacts dict")
            rows.append((website, result["content_hash"], result["outcome"],
                         json.dumps(result["contacts"], ensure_ascii=False)))
        return rows

    @staticmethod
    def _wz_store_contacts(cursor, run_id: int, rows: list[tuple]) -> set[str]:
        """Write contacts onto result rows; nothing else of the row changes.

        Only a coded or refused verdict for the same document takes them. A
        failed read never replaces a successful read of the same document,
        and counts its attempt on top of an earlier failure of that document.

        Returns:
            The websites whose row took the contacts.
        """
        from psycopg2.extras import execute_values

        written = execute_values(
            cursor,
            """
            UPDATE wz_site_results r SET contacts = CASE
                WHEN v.outcome = 'read' THEN v.payload::jsonb
                ELSE v.payload::jsonb || jsonb_build_object('attempts',
                    CASE WHEN r.contacts->>'status' = 'error'
                              AND r.contacts->>'content_hash' = v.content_hash
                         THEN COALESCE((r.contacts->>'attempts')::int, 0) + 1
                         ELSE 1 END)
                END,
                contacts_applied_at = NULL
            FROM (VALUES %s) AS v(website, content_hash, outcome, payload)
            WHERE r.run_id = """ + str(int(run_id)) + """
              AND r.website = v.website
              AND r.outcome IN ('coded', 'refused')
              AND r.content_hash = v.content_hash
              -- COALESCE: with no contacts yet the test is NULL, not false.
              AND NOT (v.outcome = 'error'
                       AND COALESCE(r.contacts->>'status' = 'ok'
                                    AND r.contacts->>'content_hash' = r.content_hash,
                                    FALSE))
            RETURNING r.website
            """,
            rows,
            fetch=True,
        )
        return {website for (website,) in written}

    def store_wz_contacts(self, run_id: int, results: list[dict]) -> set[str]:
        """Store contacts read by the interactive contacts stage.

        One transaction under the pointer lock, so it never interleaves with
        a verdict store of the same rows. Only ``wz_site_results.contacts``
        changes; verdicts, codes, pointers and attempts stay as they are.

        Args:
            run_id: The run.
            results: Dicts with ``website``, ``content_hash``, ``outcome``
                (``read`` / ``error``) and ``contacts``.

        Returns:
            The websites whose row took the contacts (a site re-classified
            onto a newer document in the meantime does not).

        Raises:
            ValueError: A result is malformed; nothing is written.
            WZBusyError: A lock wait ran out; nothing was written, retry.
        """
        rows = self._wz_validate_contacts(results)
        if not rows:
            return set()
        with self._wz_transaction(pointer_lock=True) as cursor:
            return self._wz_store_contacts(cursor, run_id, rows)

    def store_wz_contacts_batch_results(
        self: WzStore, job_id: int, run_id: int, items: list[dict]
    ) -> set[str]:
        """Resolve a contacts job's requests exactly once and store the contacts.

        The contacts counterpart of :meth:`store_wz_batch_results`: claim,
        store, count, in one transaction. The usage of the claimed lines goes
        to the run's ``contacts_*`` counters and to the job, never to the WZ
        counters; a line whose site was re-classified meanwhile is claimed
        and paid for, but its contacts are not written.

        Args:
            job_id: The contacts job.
            run_id: Its run.
            items: Dicts with ``website``, ``outcome`` (``read`` / ``error``
                / ``released``), ``result`` (a contacts result as for
                :meth:`store_wz_contacts`, None for ``released``) and
                optionally ``usage`` (``contacts_*`` increments).

        Returns:
            The websites this call resolved.
        """
        websites, outcomes, results, usage_by_site = [], [], [], {}
        for item in items:
            website, outcome = item.get("website"), item.get("outcome")
            if outcome not in self.WZ_CONTACTS_BATCH_OUTCOMES or (
                    (item.get("result") is None) != (outcome == "released")):
                raise ValueError(f"{website}: contacts item {outcome!r}")
            usage = dict(item.get("usage") or {})
            self._wz_check_usage(usage)
            usage_by_site[website] = usage
            websites.append(website)
            outcomes.append(outcome)
            if item.get("result") is not None:
                results.append(item["result"])
        rows = self._wz_validate_contacts(results)
        if not websites:
            return set()
        with self._wz_transaction(pointer_lock=True) as cursor:
            claimed = self._wz_claim_requests(cursor, job_id, websites, outcomes)
            if not claimed:
                return claimed
            self._wz_store_contacts(cursor, run_id,
                                    [row for row in rows if row[0] in claimed])
            total = self._wz_sum_usage(claimed, usage_by_site)
            self._wz_add_usage(cursor, run_id, total)
            self._wz_add_job_usage(cursor, job_id, total.get("contacts_cost_usd", 0),
                                   total.get("contacts_prompt_tokens", 0),
                                   total.get("contacts_output_tokens", 0))
            return claimed

    def get_wz_run_contacts(
        self, run_id: int, after: str | None = None, limit: int | None = None,
        pending_only: bool = False,
    ) -> list[tuple[str, dict]]:
        """The Impressum contacts a run's verdicts carry.

        Args:
            run_id: The run.
            after: Only websites sorting after this one (the last website of
                the previous page), or None from the start.
            limit: At most this many, or None for all.
            pending_only: Only contacts not yet written into ``companies``
                (``contacts_applied_at`` is NULL).

        Returns:
            ``(website, contacts)`` of its coded and refused results whose
            contacts were read successfully from their current document, by
            website. Failed reads and contacts of an older document are left
            out.
        """
        rows = self._wz_read(
            """
            SELECT website, contacts FROM wz_site_results
            WHERE run_id = %s AND outcome IN ('coded', 'refused')
              AND contacts->>'status' = 'ok'
              AND contacts->>'content_hash' = content_hash
              AND (%s::text IS NULL OR website > %s)
              AND (NOT %s OR contacts_applied_at IS NULL)
            ORDER BY website
            LIMIT %s
            """,
            (run_id, after, after, bool(pending_only), limit),
        )
        return [(website, contacts) for website, contacts in rows]

    def mark_wz_contacts_applied(self, run_id: int, websites: list[str]) -> int:
        """Record that these websites' contacts were written into companies.

        Args:
            run_id: The run.
            websites: Websites whose contacts were applied.

        Returns:
            Rows marked.
        """
        if not websites:
            return 0
        cursor = self._db.connection.cursor()
        try:
            cursor.execute(
                "UPDATE wz_site_results SET contacts_applied_at = NOW() "
                "WHERE run_id = %s AND website = ANY(%s)",
                (run_id, list(websites)),
            )
            count = cursor.rowcount
            self._db.connection.commit()
        except Exception:
            self._db.connection.rollback()
            raise
        finally:
            cursor.close()
        return count
