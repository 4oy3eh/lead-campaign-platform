"""FilterEngineLoader — loads FilterEngine data in a background QThread.

Loading 1M+ companies from the database blocks the main thread for several seconds.
This worker runs ``FilterEngine.load()`` off-thread and emits ``finished``
when done so the main window can update UI state.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from PyQt6.QtCore import QObject, QThread, pyqtSignal

from database.filter_engine import FilterContext, FilterEngine

if TYPE_CHECKING:
    from database.connection import Database

logger = logging.getLogger(__name__)


class _LoaderRunnable(QObject):
    """Runs inside the QThread — builds the snapshot; never touches the engine's state.

    Signals:
        built(int, object): The load's generation and its ``FilterContext``.
        error(int, str): The load's generation and why it failed.
    """

    built = pyqtSignal(int, object)
    error = pyqtSignal(int, str)

    def __init__(self, engine: FilterEngine, db: Database, profile_id: str,
                 generation: int) -> None:
        super().__init__()
        self._engine = engine
        self._db = db
        self._profile_id = profile_id
        self._generation = generation

    def run(self) -> None:
        """Build the snapshot on a dedicated connection and report it.

        The thread's event loop is ended here, whatever happened: ``quit()``
        is thread-safe, and a quit queued to the GUI thread would never run
        while that thread blocks in :meth:`FilterEngineLoader.wait` (close).
        """
        # Dedicated connection: the shared db.conn belongs to the GUI thread.
        # Streaming millions of rows through it would hold its transaction
        # open for the whole load and interleave with main-thread queries
        # (dashboard, DDL) on one psycopg2 connection.
        from workers.worker_base import WorkerBase

        db, own = WorkerBase.open_dedicated_db(self._db)
        try:
            ctx = self._engine.build_context(db, self._profile_id)
        except Exception as exc:
            logger.error(f"FilterEngineLoader background load failed: {exc}")
            self.error.emit(self._generation, str(exc))
        else:
            self.built.emit(self._generation, ctx)
        finally:
            if own is not None:
                try:
                    own.disconnect()
                except Exception:
                    pass
            thread = QThread.currentThread()
            if thread is not None:  # None only outside Qt's threads
                thread.quit()


class FilterEngineLoader(QObject):
    """Manages an off-thread FilterEngine load.

    Usage::

        self._loader = FilterEngineLoader(engine, db, profile_id, parent=self)
        self._loader.finished.connect(self._on_engine_loaded)
        self._loader.start()

    Calling ``start()`` while a load runs replaces it. The replaced load
    cannot be stopped (its query blocks) and still ends, but only the newest
    load installs its snapshot (on the GUI thread) and reports ``finished`` or
    ``load_error``: a replaced load may have read the data, and the sent
    history, from before the change that replaced it. A newest load whose
    thread ends without a report counts as failed, so ``is_loading()`` never
    stays True. :meth:`wait` blocks until every load thread has ended (close).
    """

    finished = pyqtSignal()
    load_error = pyqtSignal(str)

    def __init__(
        self,
        engine: FilterEngine,
        db: Database,
        profile_id: str,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self._engine = engine
        self._db = db
        self._profile_id = profile_id
        # The newest load's number; older ones are ignored when they report.
        self._generation = 0
        self._reported = True
        # Every load thread still running, with its worker and its load's
        # number, kept alive until the thread has ended (a replaced one too).
        self._running: list[tuple[QThread, _LoaderRunnable, int]] = []

    def update_params(self, db: Database, profile_id: str) -> None:
        """Update db/profile_id before the next start() call."""
        self._db = db
        self._profile_id = profile_id

    def is_loading(self) -> bool:
        """Whether the newest load has not reported yet."""
        return not self._reported

    def start(self) -> None:
        """Start a load; one that still runs is replaced and its result dropped."""
        self._generation += 1
        self._reported = False
        thread = QThread(self)
        worker = _LoaderRunnable(self._engine, self._db, self._profile_id, self._generation)
        worker.moveToThread(thread)

        thread.started.connect(worker.run)
        worker.built.connect(self._on_built)
        worker.error.connect(self._on_error)
        # The worker quits the thread itself (see _LoaderRunnable.run).
        thread.finished.connect(self._on_thread_finished)
        thread.finished.connect(thread.deleteLater)

        self._running.append((thread, worker, self._generation))
        thread.start()
        logger.debug(f"FilterEngineLoader: background load {self._generation} started")

    def _on_built(self, generation: int, ctx: FilterContext) -> None:
        """GUI thread: install the newest load's snapshot and report it."""
        if generation != self._generation:
            logger.info(f"FilterEngineLoader: load {generation} was replaced; dropped")
            return
        self._reported = True
        self._engine.install(ctx)
        logger.debug("FilterEngineLoader: load complete — emitting finished")
        self.finished.emit()

    def _on_error(self, generation: int, message: str) -> None:
        """GUI thread: the newest load failed; the engine is then not loaded."""
        if generation != self._generation:
            return
        self._reported = True
        self._engine.install(None)
        logger.error(f"Engine load error: {message}")
        self.load_error.emit(message)

    def wait(self, msecs: int | None = 30_000) -> bool:
        """Block until every load thread has ended (for shutdown and tests).

        A load cannot be cancelled (its query blocks), so the window waits for
        it on close: Qt aborts the app when it destroys a running thread.

        Args:
            msecs: Longest wait per thread; None waits until each has ended.

        Returns:
            True when no load thread runs any more.
        """
        threads = [thread for thread, _worker, _generation in self._running]
        if msecs is None:
            return all(thread.wait() for thread in threads)
        return all(thread.wait(msecs) for thread in threads)

    def _on_thread_finished(self) -> None:
        """Forget a load thread that has ended; the newest one without a report failed.

        Its result is queued before the thread ends, so a report that was
        sent has arrived by now. Without one (an emit that failed, an error
        outside ``Exception``) the load would count as running for good.
        """
        thread = self.sender()
        ended = [generation for t, _worker, generation in self._running if t is thread]
        self._running = [entry for entry in self._running if entry[0] is not thread]
        if ended == [self._generation] and not self._reported:
            self._on_error(self._generation, "the load thread ended without a result")
