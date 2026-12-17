"""Disk snapshot of the CompanyColumnStore — skip full DB scans on startup.

Cold-starting the app used to stream the entire companies table out of
PostgreSQL on every launch. This module caches the built columnar store as
one ``.npz`` file plus a small JSON meta file and reuses it when a cheap
DB-side watermark proves nothing changed since the snapshot was written:

- companies:      row count, MAX(id), MAX(updated_at)  (touch trigger —
                  created by the Alembic baseline revision)
- contact_forms:  count of 'ready' rows, MAX(updated_at)
                  (``store.has_form`` depends on the ready set)

Any mismatch, any error, a different database identity, or a missing
watermark (e.g. a test stand-in) falls back to the normal full build —
the snapshot can never make a load *wrong*, only faster. After a full build
the fresh store is written back so the next launch hits the cache.

The meta file is written AFTER the npz (its presence marks a complete
snapshot); both writes are atomic via temp-file + replace.
"""
from __future__ import annotations

import json
import logging
import time
from pathlib import Path
from typing import TYPE_CHECKING, Optional

from database.columnar_store import (
    SNAPSHOT_FORMAT_VERSION,
    CompanyColumnStore,
    build_store_from_db,
)

if TYPE_CHECKING:
    from database.connection import Database

logger = logging.getLogger(__name__)

_STORE_FILE = "company_store.npz"
_META_FILE = "company_store.meta.json"


def db_identity(db: object) -> Optional[str]:
    """Stable identity string of the PG database behind *db* (None = no PG)."""
    config = getattr(db, "config", None)
    if not isinstance(config, dict):
        return None
    keys = ("host", "port", "dbname", "database", "user")
    return "|".join(f"{k}={config.get(k)}" for k in keys)


def _read_meta(cache_dir: Path) -> Optional[dict]:
    try:
        return json.loads((cache_dir / _META_FILE).read_text(encoding="utf-8"))
    except Exception:
        return None


def _write_meta(cache_dir: Path, meta: dict) -> None:
    tmp = cache_dir / (_META_FILE + ".tmp")
    tmp.write_text(json.dumps(meta), encoding="utf-8")
    tmp.replace(cache_dir / _META_FILE)


def load_or_build_store(db: Database, cache_dir: "Path | str") -> CompanyColumnStore:
    """Return the columnar store, from disk snapshot when provably fresh.

    Args:
        db: A ``Database``. Snapshotting needs its psycopg2-style ``config``
            (the database identity) and ``db.filter_data.get_store_watermark()``;
            without a config (test stand-ins) it goes straight to a full build.
        cache_dir: Directory for the snapshot files (created on demand).

    Returns:
        CompanyColumnStore. Every failure of the snapshot itself (the
        watermark read, which returns None on error; unreadable meta; a bad
        snapshot file; a failed save) degrades to ``build_store_from_db(db)``.

    Raises:
        Exception: Whatever ``build_store_from_db(db)`` raises; the full
            build is not guarded here. ``AppDataCache._load_store`` catches
            it and retries a plain build.
    """
    cache_dir = Path(cache_dir)
    identity = db_identity(db)
    watermark = (
        db.filter_data.get_store_watermark()
        if identity is not None else None
    )

    if identity is not None and watermark is not None:
        meta = _read_meta(cache_dir)
        if (
            meta is not None
            and meta.get("format_version") == SNAPSHOT_FORMAT_VERSION
            and meta.get("db_identity") == identity
            and meta.get("watermark") == list(watermark)
        ):
            try:
                t0 = time.perf_counter()
                store = CompanyColumnStore.load_npz(cache_dir / _STORE_FILE)
                logger.info(
                    "Store snapshot HIT: %d rows in %.2fs (full DB scan skipped)",
                    store.n, time.perf_counter() - t0,
                )
                return store
            except Exception as exc:
                logger.warning(f"Store snapshot load failed, rebuilding: {exc}")

    store = build_store_from_db(db)

    # Persist for the next launch — only a real, non-empty build, and only
    # when the watermark still matches what we read before building
    # (a write landing mid-build would otherwise freeze stale data).
    if identity is not None and watermark is not None and store.n > 0:
        try:
            current = db.filter_data.get_store_watermark()
            if current == watermark:
                store.save_npz(cache_dir / _STORE_FILE)
                _write_meta(cache_dir, {
                    "format_version": SNAPSHOT_FORMAT_VERSION,
                    "db_identity": identity,
                    "watermark": list(watermark),
                    "rows": store.n,
                })
            else:
                logger.info(
                    "Store snapshot not saved: data changed during build"
                )
        except Exception as exc:
            logger.warning(f"Store snapshot save failed (non-fatal): {exc}")

    return store


__all__ = ["db_identity", "load_or_build_store"]
