"""ProfileTableCache — avoids redundant DDL calls on profile switch.

Per-profile tracking tables (`emails_sent_<uuid>`, `contact_forms_sent_<uuid>`)
are created via ``ensure_profile_tables()`` which issues 10+ DDL statements
(CREATE TABLE, ALTER, CREATE INDEX). Even when tables already exist and each
statement short-circuits, that is 10+ network round-trips to PostgreSQL — the
biggest per-switch latency source when the UI shows "not responding".

Tables persist across sessions, so we only need to run DDL once per profile
UUID per app installation. This cache:

1. Discovers existing profile tables in one query on DB connect (fast).
2. Tracks which UUIDs have verified tables in a set.
3. Returns instantly on subsequent switches — no DDL round-trips at all.

Thread safety notes:
- Discovery + ensure_if_missing are called on main thread. They briefly use
  the shared db.conn but only when strictly required (first-time creation
  of a NEW profile — rare).
- Race with FilterEngineLoader (which uses the same db.conn from a
  background QThread) is avoided by making all ensure calls synchronous
  and running BEFORE FilterEngineLoader starts.
- Fully asynchronous DDL requires a shared DB access lock across all
  workers; that is out of scope for the initial cache implementation and
  planned for a later phase once AppDataCache is in place.
"""

from __future__ import annotations

import logging
import threading
from typing import TYPE_CHECKING, Optional

from PyQt6.QtCore import QObject

from database.profile_tables import suffix as table_suffix

if TYPE_CHECKING:
    from database.connection import Database

logger = logging.getLogger(__name__)


class ProfileTableCache(QObject):
    """Tracks which profile UUIDs already have their per-profile tables.

    On DB connect, discovers existing profile tables via one pg_catalog scan
    so subsequent profile switches skip DDL entirely.
    Only runs synchronous DDL on the very first encounter of a new profile.
    """

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._ensured: set[str] = set()
        self._lock = threading.RLock()

    # -----------------------------------------------------------------
    # Discovery
    # -----------------------------------------------------------------
    def discover(self, db: object, profile_ids: list[str]) -> None:
        """Populate the cache from one existence query per DB backend.

        Runs synchronously — one query total, typically <50ms even on remote
        PostgreSQL. Safe to call from main thread.
        """
        with self._lock:
            self._ensured.clear()

        if db is None or not getattr(db, 'is_connected', lambda: False)():
            return

        try:
            existing_suffixes = self._query_existing_suffixes(db)
        except Exception as exc:
            logger.warning(f"ProfileTableCache discovery failed: {exc}")
            return

        found: set[str] = set()
        for pid in profile_ids:
            suffix = table_suffix(pid)
            # Both emails_sent_<sfx> and contact_forms_sent_<sfx> must exist
            if suffix in existing_suffixes:
                found.add(pid)

        with self._lock:
            self._ensured |= found

        logger.debug(
            f"ProfileTableCache discovered {len(found)}/{len(profile_ids)} "
            f"profiles with existing tables"
        )

    def _query_existing_suffixes(self, db: object) -> set[str]:
        """Return set of suffixes that have BOTH emails_sent_<sfx> and forms."""
        conn = getattr(db, 'conn', None)
        if conn is None:
            return set()

        cursor = conn.cursor()
        try:
            cursor.execute(
                "SELECT tablename FROM pg_catalog.pg_tables "
                "WHERE schemaname = 'public' AND ("
                "tablename LIKE 'emails_sent_%' OR "
                "tablename LIKE 'contact_forms_sent_%')"
            )
            names = [row[0] for row in cursor.fetchall()]
        except Exception:
            # Leave the psycopg2 connection usable; otherwise every subsequent
            # query on this conn would fail with InFailedSqlTransaction.
            try:
                conn.rollback()
            except Exception:
                pass
            raise
        finally:
            cursor.close()

        emails_suffixes: set[str] = set()
        forms_suffixes: set[str] = set()
        for n in names:
            if n.startswith('emails_sent_'):
                emails_suffixes.add(n[len('emails_sent_'):])
            elif n.startswith('contact_forms_sent_'):
                forms_suffixes.add(n[len('contact_forms_sent_'):])
        return emails_suffixes & forms_suffixes

    # -----------------------------------------------------------------
    # Cache checks + ensure
    # -----------------------------------------------------------------
    def is_ensured(self, profile_id: str) -> bool:
        """True if tables for *profile_id* are known to exist."""
        with self._lock:
            return profile_id in self._ensured

    def mark_ensured(self, profile_id: str) -> None:
        """Manually add *profile_id* to the ensured set."""
        with self._lock:
            self._ensured.add(profile_id)

    def clear(self) -> None:
        """Wipe the cache (e.g. on DB reconnect to a different database)."""
        with self._lock:
            self._ensured.clear()

    def ensure_if_missing(self, db: Optional[Database], profile_id: str) -> bool:
        """Guarantee tables exist for *profile_id*, running DDL only on miss.

        Cache hit → instant no-op (True returned).
        Cache miss → synchronous DDL on caller thread, then mark ensured.

        Returns True if tables are now known to exist, False if DDL failed
        or the DB is not connected. Callers should not treat False as fatal:
        subsequent sent-history reads will return {} until tables exist.
        """
        if not profile_id:
            return False
        with self._lock:
            if profile_id in self._ensured:
                return True

        if db is None or not getattr(db, 'is_connected', lambda: False)():
            return False

        try:
            db.profile_tables.ensure_profile_tables(profile_id)
        except Exception as exc:
            logger.warning(f"ProfileTableCache ensure_profile_tables({profile_id}) failed: {exc}")
            return False

        with self._lock:
            self._ensured.add(profile_id)
        return True
