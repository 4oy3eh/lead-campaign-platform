"""The bulk reads behind the in-memory campaign filter engine.

The engine (``database/filter_engine.py``) loads every company once into a
columnar store and the sent history of the active profile and of all
profiles; ``store_snapshot.py`` reuses a stored copy while the watermark says
nothing it reads has changed.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Optional

from database.profile_tables import table_name

if TYPE_CHECKING:
    from datetime import datetime

    from database.columnar_store import CompanyColumnStore
    from database.connection import Database
    from database.filter_engine import CompanyRecord

logger = logging.getLogger(__name__)


class FilterDataRepository:
    """Company and sent-history loads for the filter engine (``db.filter_data``)."""

    def __init__(self, db: Database) -> None:
        """Bind to a database.

        Args:
            db: The connection owner; ``db.connection`` is read on every call.
        """
        self._db = db

    def load_filter_data(self) -> dict[int, CompanyRecord]:
        """Load all companies with minimal fields for in-memory filter evaluation.

        Returns:
            Dict mapping company ID → CompanyRecord. Empty dict on error.
        """
        from database.filter_engine import CompanyRecord

        if self._db.conn is None:
            return {}
        try:
            cur = self._db.connection.cursor()
            cur.execute(
                "SELECT DISTINCT company_id FROM contact_forms WHERE status = 'ready'"
            )
            form_ready_ids: set[int] = {row[0] for row in cur.fetchall()}

            cur.execute("""
                SELECT id, email, website, ceo_name, ceo_gender,
                       country, plz, city, industry, phone,
                       address, junk_website,
                       industry_ai_category, industry_ai_subcategory,
                       source, name
                FROM companies
            """)
            companies: dict[int, CompanyRecord] = {}
            for row in cur.fetchall():
                cid = row[0]
                plz = (row[6] or '').strip()
                city = (row[7] or '').strip()
                address = (row[10] or '').strip()
                address_key = f"{plz}|{city.lower()[:20]}|{address.lower()[:20]}"
                companies[cid] = CompanyRecord(
                    id=cid,
                    email=(row[1] or '').strip(),
                    website=(row[2] or '').strip(),
                    ceo_name=(row[3] or '').strip(),
                    ceo_gender=(row[4] or '').strip(),
                    country=(row[5] or '').strip(),
                    plz=plz,
                    city=city,
                    industry=(row[8] or '').strip(),
                    industry_ai_category=(row[12] or '').strip(),
                    industry_ai_subcategory=(row[13] or '').strip(),
                    phone=(row[9] or '').strip(),
                    address_key=address_key if (plz or city) else '',
                    source=(row[14] or '').strip(),
                    junk=bool(row[11]),
                    has_form_ready=(cid in form_ready_ids),
                    name=(row[15] or '').strip(),
                )
            logger.debug(f"load_filter_data: loaded {len(companies)} companies")
            return companies
        except Exception as exc:
            logger.error(f"load_filter_data failed: {exc}")
            try:
                self._db.connection.rollback()
            except Exception:
                pass
            return {}

    def load_filter_data_columnar(self) -> CompanyColumnStore:
        """Stream all companies into a columnar store for the filter engine.

        Preferred over :meth:`load_filter_data` for large datasets: rows are
        fetched through a server-side cursor in chunks and ingested directly
        into numpy-backed columns, so neither the full row list nor a
        per-company object dict is ever materialised.

        Returns:
            CompanyColumnStore; empty store on error.
        """
        from database.columnar_store import CompanyColumnStore, StoreBuilder

        if self._db.conn is None:
            return CompanyColumnStore.empty()
        try:
            cur = self._db.connection.cursor()
            cur.execute(
                "SELECT DISTINCT company_id FROM contact_forms WHERE status = 'ready'"
            )
            form_ready_ids: set[int] = {row[0] for row in cur.fetchall()}
            cur.close()

            builder = StoreBuilder()
            # Named (server-side) cursor: rows arrive in fetchmany batches
            # instead of one giant fetchall; each batch is ingested through
            # the column-wise add_rows() fast path.
            stream = self._db.connection.cursor(name="filter_data_stream")
            stream.itersize = 50000
            stream.execute("""
                SELECT id, email, website, ceo_name, ceo_gender,
                       country, plz, city, industry, phone,
                       address, junk_website, source, name
                FROM companies
            """)
            while True:
                chunk = stream.fetchmany(50000)
                if not chunk:
                    break
                builder.add_rows(chunk, form_ready_ids)
            stream.close()

            store = builder.finalize()
            logger.debug(f"load_filter_data_columnar: loaded {store.n} companies")
            return store
        except Exception as exc:
            logger.error(f"load_filter_data_columnar failed: {exc}")
            try:
                self._db.connection.rollback()
            except Exception:
                pass
            return CompanyColumnStore.empty()

    def load_sent_history(self, profile_id: str) -> dict[int, datetime]:
        """Return sent history for the active profile as ``{company_id: latest_sent_at}``.

        Fast path: one indexed GROUP BY over ``sent_log``. Falls back to the
        legacy per-profile UNION when sent_log is unavailable (old DB, failed
        migration) — semantics are identical, see test_sent_log parity tests.

        Args:
            profile_id: Profile UUID used to derive table names / profile_key.

        Returns:
            Dict mapping company_id → latest datetime sent. Empty on error.
        """
        from datetime import datetime

        if self._db.conn is None:
            return {}
        if self._db.sent_log.available():
            try:
                cur = self._db.connection.cursor()
                cur.execute(
                    "SELECT company_id, MAX(sent_at) FROM sent_log "
                    "WHERE profile_key = %s GROUP BY company_id",
                    (self._db.sent_log.profile_key(profile_id),),
                )
                result: dict[int, datetime] = {}
                for cid, sent_at in cur.fetchall():
                    result[cid] = sent_at if isinstance(sent_at, datetime) else datetime.min
                cur.close()
                logger.debug(
                    f"load_sent_history({profile_id}) via sent_log: {len(result)} entries"
                )
                return result
            except Exception as exc:
                logger.error(f"load_sent_history via sent_log failed: {exc}")
                try:
                    self._db.connection.rollback()
                except Exception:
                    pass
                # fall through to the legacy UNION path
        tbl_e = table_name('emails_sent', profile_id)
        tbl_f = table_name('contact_forms_sent', profile_id)
        try:
            cur = self._db.connection.cursor()
            cur.execute(
                "SELECT tablename FROM pg_catalog.pg_tables "
                "WHERE schemaname = 'public' AND tablename = ANY(%s)",
                ([tbl_e, tbl_f],),
            )
            existing = {row[0] for row in cur.fetchall()}

            parts: list[str] = []
            if tbl_e in existing:
                parts.append(
                    f"SELECT company_id, sent_at FROM {tbl_e} "
                    f"WHERE company_id IS NOT NULL AND sent_at IS NOT NULL"
                )
            if tbl_f in existing:
                parts.append(
                    f"SELECT company_id, sent_at FROM {tbl_f} "
                    f"WHERE company_id IS NOT NULL AND sent_at IS NOT NULL"
                )
            if not parts:
                return {}

            # UNION raw rows first, then do a single GROUP BY.
            # Avoids the "column sent_at does not exist" error that occurs when
            # wrapping inner MAX() results with another MAX(sent_at) reference.
            query = (
                "SELECT company_id, MAX(sent_at) FROM ("
                + " UNION ALL ".join(parts)
                + ") AS t GROUP BY company_id"
            )
            cur.execute(query)
            result: dict[int, datetime] = {}
            for row in cur.fetchall():
                cid, sent_at = row[0], row[1]
                if cid is not None and sent_at is not None:
                    result[cid] = sent_at if isinstance(sent_at, datetime) else datetime.min
            logger.debug(f"load_sent_history({profile_id}): {len(result)} entries")
            return result
        except Exception as exc:
            logger.error(f"load_sent_history failed: {exc}")
            try:
                self._db.connection.rollback()
            except Exception:
                pass
            return {}

    def load_sent_history_all_profiles(self) -> dict[int, datetime]:
        """Return sent history across ALL profiles as ``{company_id: latest_sent_at}``.

        Fast path: one GROUP BY over ``sent_log`` — this is the query that
        used to be a UNION ALL over two tables per profile and grew linearly
        with the number of profiles. Falls back to that legacy UNION when
        sent_log is unavailable.

        Returns:
            Dict mapping company_id → latest datetime sent. Empty on error.
        """
        from datetime import datetime

        if self._db.conn is None:
            return {}
        if self._db.sent_log.available():
            try:
                cur = self._db.connection.cursor()
                # Parity note: the legacy UNION only scans per-profile tables
                # (LIKE 'emails_sent_%'), never the base tables — exclude the
                # base-key rows here so both paths return identical results.
                cur.execute(
                    "SELECT company_id, MAX(sent_at) FROM sent_log "
                    "WHERE profile_key <> %s GROUP BY company_id",
                    (self._db.sent_log.BASE_KEY,),
                )
                result: dict[int, datetime] = {}
                for cid, sent_at in cur.fetchall():
                    result[cid] = sent_at if isinstance(sent_at, datetime) else datetime.min
                cur.close()
                logger.debug(
                    f"load_sent_history_all_profiles via sent_log: {len(result)} entries"
                )
                return result
            except Exception as exc:
                logger.error(f"load_sent_history_all_profiles via sent_log failed: {exc}")
                try:
                    self._db.connection.rollback()
                except Exception:
                    pass
                # fall through to the legacy UNION path
        try:
            email_tables = self._db.profile_tables.get_all_profile_table_names('emails_sent')
            form_tables = self._db.profile_tables.get_all_profile_table_names('contact_forms_sent')

            parts: list[str] = []
            for tbl in email_tables:
                parts.append(
                    f"SELECT company_id, sent_at FROM {tbl} "
                    f"WHERE company_id IS NOT NULL AND sent_at IS NOT NULL"
                )
            for tbl in form_tables:
                parts.append(
                    f"SELECT company_id, sent_at FROM {tbl} "
                    f"WHERE company_id IS NOT NULL AND sent_at IS NOT NULL"
                )
            if not parts:
                return {}

            query = (
                "SELECT company_id, MAX(sent_at) FROM ("
                + " UNION ALL ".join(parts)
                + ") AS t GROUP BY company_id"
            )
            cur = self._db.connection.cursor()
            cur.execute(query)
            result: dict[int, datetime] = {}
            for row in cur.fetchall():
                cid, sent_at = row[0], row[1]
                if cid is not None and sent_at is not None:
                    result[cid] = sent_at if isinstance(sent_at, datetime) else datetime.min
            logger.debug(f"load_sent_history_all_profiles: {len(result)} entries")
            return result
        except Exception as exc:
            logger.error(f"load_sent_history_all_profiles failed: {exc}")
            try:
                self._db.connection.rollback()
            except Exception:
                pass
            return {}

    def get_store_watermark(self) -> "Optional[tuple]":
        """Return a cheap fingerprint of everything the columnar store reads.

        Components: companies (row count, max id, max updated_at) and the
        contact-forms ready set (count of 'ready' rows, max updated_at) —
        ``has_form`` in the store depends on the latter.

        Returns:
            Tuple of stringified values, or None when unavailable (missing
            updated_at column, no connection, query error) — callers must
            then skip the snapshot and do a full load.
        """
        if self._db.conn is None:
            return None
        try:
            cur = self._db.connection.cursor()
            cur.execute(
                "SELECT COUNT(*), COALESCE(MAX(id), 0), MAX(updated_at) "
                "FROM companies"
            )
            c_count, c_max_id, c_max_upd = cur.fetchone()
            cur.execute(
                "SELECT COUNT(*) FILTER (WHERE status = 'ready'), "
                "MAX(updated_at) FROM contact_forms"
            )
            f_ready, f_max_upd = cur.fetchone()
            cur.close()
            return (
                str(c_count), str(c_max_id), str(c_max_upd),
                str(f_ready), str(f_max_upd),
            )
        except Exception as exc:
            logger.warning(f"get_store_watermark failed: {exc}")
            try:
                self._db.connection.rollback()
            except Exception:
                pass
            return None
