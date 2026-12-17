"""AppDataCache — session-lifetime cache for FilterEngine data sources.

Motivation:
    The old flow refetched ALL of the following on every profile switch:
      1) load_filter_data()           — SELECT * FROM companies  (global data)
      2) load_sent_history(profile)   — per-profile UNION
      3) load_sent_history_all_profiles()  — cross-profile UNION (grows with sends)

    Query 1 is identical for every profile — refetching it on profile switch is
    pure waste. Queries 2/3 only change when a send actually happens. Caching
    with strict invalidation makes profile switches instant in the common case.

Design:
    Three lazy slots. Each returns cached data if present; otherwise loads
    from DB, memoises, and returns. Invalidation clears the slot(s) so the
    next read triggers a fresh load.

Thread safety:
    All state is guarded by an RLock. Loads happen while the lock is held so
    concurrent readers on the same key coalesce into one DB round-trip. That
    is acceptable here because loads are already off the main thread (via
    FilterEngineLoader) and we serialize by DB connection anyway.

Invalidation contract (see main_window wiring):
    - Any email/form/followup send    -> invalidate_sent(profile_id)
    - Company import / enrichment /
      junk validation / manual edit   -> invalidate_companies()
    - DB reconnect                    -> clear_all()
"""

from __future__ import annotations

import logging
import threading
from datetime import datetime
from typing import TYPE_CHECKING, Any, Optional

if TYPE_CHECKING:
    from database.connection import Database

logger = logging.getLogger(__name__)


class AppDataCache:
    """Session-lifetime cache for the three DB slices FilterEngine loads.

    Keys:
        companies:               global (single slot)
        sent_history_per_profile: keyed by profile UUID string
        sent_history_all:        global (single slot)

    The cache never expires by time — only by explicit invalidation. That
    matches the app's data-change model: nothing mutates behind our back,
    every mutation goes through a Qt signal we can hook.
    """

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._companies: Optional[dict[int, Any]] = None
        self._store: Optional[Any] = None  # CompanyColumnStore
        self._sent_per_profile: dict[str, dict[int, datetime]] = {}
        self._sent_all: Optional[dict[int, datetime]] = None

    # =================================================================
    # Read paths — lazy load on miss
    # =================================================================
    def get_companies(self, db: Database) -> dict[int, Any]:
        """Return the global companies map, loading from DB on first miss."""
        with self._lock:
            if self._companies is None:
                logger.debug("AppDataCache: companies MISS -> loading from DB")
                self._companies = db.filter_data.load_filter_data()
            else:
                logger.debug("AppDataCache: companies HIT (%d entries)", len(self._companies))
            return self._companies

    def get_company_store(self, db: Database) -> Any:
        """Return the columnar company store, loading from DB on first miss.

        This is the FilterEngine's primary read path; the record-dict slot
        (:meth:`get_companies`) stays for legacy consumers but is no longer
        populated by the engine, so in the common flow only the compact
        columnar arrays live in memory.

        A miss goes through the disk-snapshot layer
        (:func:`database.store_snapshot.load_or_build_store`): when the DB
        watermark proves nothing changed since the last full build, the
        store loads from one local ``.npz`` in seconds instead of streaming
        the whole companies table out of PostgreSQL.
        """
        with self._lock:
            if self._store is None:
                logger.debug("AppDataCache: company store MISS -> snapshot/DB load")
                self._store = self._load_store(db)
            else:
                logger.debug("AppDataCache: company store HIT (%d rows)", self._store.n)
            return self._store

    @staticmethod
    def _load_store(db: Database) -> Any:
        """Load the store via the snapshot layer; fall back to a plain build."""
        try:
            from shared.paths import get_app_data_dir
            from database.store_snapshot import load_or_build_store

            return load_or_build_store(db, get_app_data_dir() / "cache")
        except Exception as exc:
            logger.warning(f"Snapshot layer unavailable, plain DB build: {exc}")
            from database.columnar_store import build_store_from_db

            return build_store_from_db(db)

    def get_sent_history(self, db: Database, profile_id: str) -> dict[int, datetime]:
        """Return per-profile sent history, loading from DB on first miss."""
        if not profile_id:
            return {}
        with self._lock:
            hit = self._sent_per_profile.get(profile_id)
            if hit is None:
                logger.debug("AppDataCache: sent_history[%s] MISS -> loading from DB", profile_id)
                loaded = db.filter_data.load_sent_history(profile_id)
                self._sent_per_profile[profile_id] = loaded
                return loaded
            logger.debug("AppDataCache: sent_history[%s] HIT (%d entries)", profile_id, len(hit))
            return hit

    def get_sent_history_all_profiles(self, db: Database) -> dict[int, datetime]:
        """Return cross-profile sent history, loading from DB on first miss."""
        with self._lock:
            if self._sent_all is None:
                logger.debug("AppDataCache: sent_all MISS -> loading from DB")
                self._sent_all = db.filter_data.load_sent_history_all_profiles()
            else:
                logger.debug("AppDataCache: sent_all HIT (%d entries)", len(self._sent_all))
            return self._sent_all

    # =================================================================
    # Invalidation
    # =================================================================
    def invalidate_companies(self) -> None:
        """Drop cached companies. Next read triggers a fresh DB load."""
        with self._lock:
            self._companies = None
            self._store = None
        logger.debug("AppDataCache: companies invalidated")

    def invalidate_sent(self, profile_id: Optional[str] = None) -> None:
        """Drop sent-history for one profile (or all) plus the cross-profile slot.

        Any send from any profile changes the cross-profile UNION, so ``sent_all``
        is always cleared. Pass ``profile_id=None`` to also drop every
        per-profile entry (useful after mass operations).
        """
        with self._lock:
            if profile_id is None:
                self._sent_per_profile.clear()
            else:
                self._sent_per_profile.pop(profile_id, None)
            self._sent_all = None
        logger.debug("AppDataCache: sent invalidated (profile_id=%r)", profile_id)

    def clear_all(self) -> None:
        """Full wipe — call on DB reconnect."""
        with self._lock:
            self._companies = None
            self._store = None
            self._sent_per_profile.clear()
            self._sent_all = None
        logger.debug("AppDataCache: all cleared")

    # =================================================================
    # Introspection (for logs / dashboard)
    # =================================================================
    def state(self) -> dict[str, Any]:
        """Return a snapshot of cache occupancy for debug logging."""
        with self._lock:
            return {
                "companies_loaded": self._companies is not None,
                "companies_count": len(self._companies) if self._companies else 0,
                "store_loaded": self._store is not None,
                "store_count": self._store.n if self._store is not None else 0,
                "profiles_cached": list(self._sent_per_profile.keys()),
                "sent_all_loaded": self._sent_all is not None,
            }
