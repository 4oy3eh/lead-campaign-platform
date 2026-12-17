"""WZCodeLoader — reads the WZ 2025 codes snapshot in a background QThread.

Reading the codes of ~2.4M analysed companies takes seconds, so it never runs
on the GUI thread. Steps, all on the worker thread with a dedicated database
connection:

1. fingerprint the WZ tables (``get_wz_fingerprint``);
2. take the disk cache when it is fresh, else stream the codes from SQL
   (an outdated cache is emitted first, marked ``stale``, so the UI can show
   the previous numbers meanwhile);
3. align the codes to the filter engine's current company rows;
4. count companies and websites per tree node.

Results arrive on the GUI thread through the ``loaded`` signal; nothing here
touches a widget. :meth:`WZCodeLoader.cancel` stops a load from the GUI thread
(the app is closing): it cancels the query running on the dedicated
connection (``conn.cancel()``) and the worker skips every later step, so the
thread ends within seconds and can be waited for.
"""
from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Optional

from PyQt6.QtCore import QObject, Qt, QThread, pyqtSignal

from database.wz.code_store import (
    WZAligned,
    WZCodeStore,
    WZCounts,
    WZLoadCancelled,
    count_by_node,
    load_or_build_wz_store,
)

if TYPE_CHECKING:
    from database.columnar_store import CompanyColumnStore

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class WZCodeLoadResult:
    """One loaded WZ snapshot with everything derived from it.

    Attributes:
        store: The codes per company.
        counts: Companies and websites per tree node.
        aligned: Codes aligned to ``aligned_store`` (None without one).
        aligned_store: The company store ``aligned`` belongs to; the engine
            uses ``aligned`` only while it still holds that very store.
        stale: True for an outdated cache shown while the fresh read runs.
        loaded_at: When the result was produced.
    """

    store: WZCodeStore
    counts: WZCounts
    aligned: Optional[WZAligned]
    aligned_store: Optional[CompanyColumnStore]
    stale: bool
    loaded_at: datetime


def build_result(store: WZCodeStore, main_store: Optional[CompanyColumnStore], stale: bool) -> WZCodeLoadResult:
    """Align and count one snapshot.

    Args:
        store: The codes per company.
        main_store: The filter engine's company store, or None.
        stale: Whether *store* is an outdated cache.

    Returns:
        The result to hand to the GUI thread.
    """
    aligned = store.aligned_to(main_store) if main_store is not None else None
    counts = count_by_node(store, main_store=main_store, aligned=aligned)
    return WZCodeLoadResult(store, counts, aligned, main_store, stale, datetime.now())


class _LoadJob(QObject):
    """Runs inside the QThread and does the blocking work."""

    loaded = pyqtSignal(object)
    failed = pyqtSignal(str)
    done = pyqtSignal()

    def __init__(self, db: object, cache_dir: Path,
                 main_store_provider: Callable[[], Optional[CompanyColumnStore]]) -> None:
        super().__init__()
        self._db = db
        self._cache_dir = cache_dir
        self._main_store = main_store_provider
        self._cancelled = threading.Event()
        self._own_lock = threading.Lock()
        self._own: object | None = None

    def cancel(self) -> None:
        """[GUI thread] Stop the load: cancel its running query, skip the rest."""
        self._cancelled.set()
        with self._own_lock:
            conn = getattr(self._own, "conn", None)
            if conn is not None:
                try:
                    conn.cancel()  # psycopg2: safe from another thread
                except Exception as exc:  # noqa: BLE001 - nothing running / closed
                    logger.debug(f"Cancelling the WZ code query: {exc}")

    def _stop_requested(self) -> bool:
        """Polled by the load between steps and chunks."""
        return self._cancelled.is_set()

    def _emit(self, store: WZCodeStore, stale: bool) -> None:
        """Align, count and emit one snapshot unless the load was cancelled."""
        if self._cancelled.is_set():
            raise WZLoadCancelled()
        result = build_result(store, self._main_store(), stale=stale)
        if self._cancelled.is_set():
            raise WZLoadCancelled()
        self.loaded.emit(result)

    def run(self) -> None:
        """Load, align, count; emit the result or the error."""
        from workers.worker_base import WorkerBase

        db, own = WorkerBase.open_dedicated_db(self._db)
        with self._own_lock:
            self._own = own
        try:
            if own is None:
                raise RuntimeError("no dedicated database connection for the WZ codes")
            store = load_or_build_wz_store(
                db, self._cache_dir, on_stale=lambda old: self._emit(old, stale=True),
                should_stop=self._stop_requested)
            self._emit(store, stale=False)
        except Exception as exc:  # noqa: BLE001 - reported to the UI and logged
            if self._cancelled.is_set():
                logger.info(f"WZ code load cancelled ({type(exc).__name__})")
            else:
                logger.exception("Loading the WZ codes failed")
                self.failed.emit(str(exc))
        finally:
            with self._own_lock:
                self._own = None
            if own is not None:
                try:
                    own.disconnect()
                except Exception as exc:  # noqa: BLE001 - closing only
                    logger.debug(f"Closing the WZ loader connection failed: {exc}")
            self.done.emit()


class WZCodeLoader(QObject):
    """Starts background WZ code loads, one at a time.

    A :meth:`start` while a load runs is remembered and runs right after it,
    so the last request always wins without two loads competing.

    Signals:
        loaded(object): A :class:`WZCodeLoadResult` (possibly ``stale``).
        failed(str): The load failed; the previous result stays valid.

    Args:
        db_provider: Returns the app's current database manager.
        cache_dir: Directory of the disk cache.
        main_store_provider: Returns the filter engine's company store (or
            None while it is not loaded); called on the worker thread.
        parent: Owner.
    """

    loaded = pyqtSignal(object)
    failed = pyqtSignal(str)

    def __init__(self, db_provider: Callable[[], object], cache_dir: Path,
                 main_store_provider: Callable[[], Optional[CompanyColumnStore]],
                 parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._db_provider = db_provider
        self._cache_dir = Path(cache_dir)
        self._main_store = main_store_provider
        self._thread: QThread | None = None
        self._job: _LoadJob | None = None
        self._pending = False
        self._closed = False

    def is_loading(self) -> bool:
        """Whether a load runs now."""
        return self._thread is not None

    def start(self) -> None:
        """Load now, or right after the running load (never after :meth:`cancel`)."""
        if self._closed:
            return
        if self._thread is not None:
            self._pending = True
            return
        db = self._db_provider()
        if db is None:
            return
        self._pending = False
        thread = QThread(self)
        job = _LoadJob(db, self._cache_dir, self._main_store)
        job.moveToThread(thread)
        thread.started.connect(job.run)
        job.loaded.connect(self.loaded)
        job.failed.connect(self.failed)
        # Direct: QThread.quit() is thread-safe, and a queued call would wait
        # for the GUI thread, which blocks in wait() while the app closes.
        # PyQt6 accepts a connection type (``connect(slot[, type])``), its stub
        # types connect(slot) only.
        job.done.connect(thread.quit, Qt.ConnectionType.DirectConnection)  # ty: ignore[too-many-positional-arguments]
        thread.finished.connect(self._on_finished)
        thread.finished.connect(job.deleteLater)
        thread.finished.connect(thread.deleteLater)
        self._thread, self._job = thread, job
        thread.start()

    def cancel(self) -> None:
        """Stop the running load and start none after it (the app is closing).

        Follow with :meth:`wait`: the thread then ends within seconds (a
        count in progress finishes, nothing else runs).
        """
        self._closed = True
        self._pending = False
        if self._job is not None:
            self._job.cancel()

    def wait(self, msecs: int | None = 30_000) -> bool:
        """Block until the running load ends (for shutdown and tests).

        Args:
            msecs: Longest wait; None waits until it ends.

        Returns:
            True when no load runs any more.
        """
        thread = self._thread
        if thread is None:
            return True
        return thread.wait() if msecs is None else thread.wait(msecs)

    def _on_finished(self) -> None:
        """Forget the finished thread; run a load requested meanwhile."""
        self._thread, self._job = None, None
        if self._pending:
            self.start()
