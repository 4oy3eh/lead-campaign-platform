#!/usr/bin/env python3
"""WorkerBase — shared QThread plumbing for all background workers.

Centralises the two conventions that prevent the classic failure modes seen
across this codebase's workers:

1. **Never shadow ``QThread.finished``.** A custom ``finished = pyqtSignal(...)``
   on a QThread subclass hides the built-in ``QThread.finished`` signal. The
   UI/controller then has no reliable "the thread has actually stopped" signal,
   so it tends to drop the last reference to the worker from inside the custom
   handler — while ``run()`` may still be unwinding — risking
   "QThread: Destroyed while thread is still running" crashes.

   Rule: subclasses name their domain-completion signal something else
   (e.g. ``finished_stats``, ``done``, ``export_finished``) and the owner wires
   disposal to the built-in ``QThread.finished`` via :func:`wait_and_release`.

2. **Cooperative stop + interruptible sleep.** ``stop()`` flips ``_running``;
   :meth:`_sleep` wakes promptly (every 200 ms) so a user stop is honoured
   without waiting out a long delay.

This base intentionally declares **no** completion signal of its own: the
existing workers have heterogeneous completion signatures (``dict``, ``()``,
``(int, int)``, ``(int, int, int)`` …) tied to their domain, and forcing a
single shape would be a lie. The base only owns lifecycle plumbing.
"""
from __future__ import annotations

import json
import logging
import time
from datetime import datetime
from typing import TYPE_CHECKING, Any, Callable, Optional

from PyQt6.QtCore import QObject, QThread

from shared.delivery_outcome import shown_error
from shared.i18n import tr
from shared.i18n_keys import K

if TYPE_CHECKING:
    from database.connection import Database

logger = logging.getLogger(__name__)

# One JSON object per line, appended when a delivered message could not be
# recorded. Read by a human (or a future replay tool) — never by the app.
UNRECORDED_SENDS_LOG = "unrecorded_sends.jsonl"


class OwnConnectionError(RuntimeError):
    """A thread could not open its own DB connection; nothing was read or written.

    Raised by :meth:`WorkerBase.open_own_db` before any query. The message is
    the server's reason.
    """


class WorkerBase(QThread):
    """QThread base providing cooperative stop and interruptible sleep.

    Subclasses implement :meth:`run` and emit their own domain signals. They
    must NOT define a signal named ``finished`` (see module docstring).
    """

    def __init__(self, parent: Optional[QObject] = None) -> None:
        """Initialise the worker in the running state.

        Args:
            parent: Optional Qt parent. Usually omitted for QThread workers.
        """
        super().__init__(parent)
        self._running = True

    def stop(self) -> None:
        """Request a graceful stop; the run loop checks ``_running``/``is_stopped``."""
        self._running = False

    @property
    def is_stopped(self) -> bool:
        """True once :meth:`stop` has been called."""
        return not self._running

    def _sleep(self, seconds: float) -> None:
        """Sleep up to *seconds*, waking every 200 ms to honour :meth:`stop`.

        Args:
            seconds: Maximum sleep duration. Returns early when stopped.
        """
        deadline = time.monotonic() + seconds
        while self._running:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            time.sleep(min(0.2, remaining))

    @staticmethod
    def open_dedicated_db(shared_db):
        """Open a thread-private DB connection mirroring *shared_db*.

        A psycopg2 connection must not be used from a thread other than the
        one that created it (it corrupts the protocol). A worker that writes
        to the DB from its own thread therefore opens its own connection and
        uses it for the lifetime of ``run()``.

        Args:
            shared_db: The manager handed to the worker (lives on the GUI
                thread); its ``config`` holds the connection parameters. A
                stand-in without one (tests) is used as it is.

        Returns:
            Tuple ``(db, own)``:

            - *shared_db* has settings: a new manager twice, ``(own, own)``;
              the caller must ``own.disconnect()`` in a ``finally``. When the
              server refuses, ``connect()``'s False is ignored: *own* has no
              connection (``conn`` is None) and the worker fails on its first
              query. It does not fall back to *shared_db*.
            - *shared_db* has no settings (a test stand-in), or building the
              manager raised: ``(shared_db, None)``.

            :meth:`open_own_db` raises instead of either.
        """
        try:
            if getattr(shared_db, "config", None):
                from database.connection import Database
                own = Database(shared_db.config)
                own.connect(quiet=True)
                return own, own
        except Exception as exc:
            logger.warning(
                f"Could not open dedicated DB connection: {exc}; using shared"
            )
        return shared_db, None

    @staticmethod
    def open_own_db(shared_db: Any) -> Database:
        """Open a connection for the calling thread; never fall back to *shared_db*.

        Unlike :meth:`open_dedicated_db`, which returns a manager without a
        connection when the server refuses (and the shared one for a manager
        without settings), a failure raises: the caller stops before any query.

        Args:
            shared_db: The app's manager (lives on the GUI thread); its
                ``config`` holds the connection parameters. Never touched
                beyond that.

        Returns:
            A connected manager of its own. The caller must ``disconnect()``
            it in a ``finally``.

        Raises:
            OwnConnectionError: No settings to mirror, or the server refused;
                the message says why (the server's own text, else a
                translated reason).
        """
        from database.connection import Database

        config = getattr(shared_db, "config", None)
        if not config:
            raise OwnConnectionError(tr(K.settings.own_db_no_settings))
        own = Database(config)
        if not own.connect(quiet=True):
            raise OwnConnectionError(own.last_error or tr(K.settings.own_db_refused))
        return own

    @staticmethod
    def record_delivery(
        db,
        write: Callable[[], Any],
        journal_entry: dict,
        attempts: int = 2,
    ) -> bool:
        """Record a message that has already left the building.

        Delivery and bookkeeping are separate failure domains: once SMTP has
        accepted a message it cannot be un-sent, so a failing DB write must
        never propagate to a caller that would react by sending again. This
        helper absorbs the failure instead, and is the only sanctioned way to
        persist a send result.

        A failed write is retried once — reconnecting first when the
        connection itself died, which is the common case in a campaign that
        idles for minutes between sends. If it still fails, the record is
        appended to ``logs/unrecorded_sends.jsonl`` so the send is not lost
        entirely: without it the recipient has the mail while the database
        does not, which means no followup for that company and a duplicate
        from the next campaign (the exclusion filters read the same table).

        Args:
            db: Manager owning the connection; revived in place between tries.
            write: Zero-argument callable performing the write. Closing over
                *db* is safe — reconnecting replaces the connection on the
                same manager object.
            journal_entry: Identifying fields to journal if the write is lost
                (company id, recipient, channel). Must be JSON-serialisable.
            attempts: Total tries, including the first.

        Returns:
            True when the record was persisted, False when it was journalled.
        """
        last_error: Optional[BaseException] = None
        for attempt in range(attempts):
            try:
                write()
                if attempt:
                    logger.info(f"Send record persisted on retry {attempt + 1}")
                return True
            except Exception as exc:
                last_error = exc
                logger.warning(
                    f"Recording a delivered message failed "
                    f"(attempt {attempt + 1}/{attempts}): {exc}"
                )
                if attempt + 1 < attempts:
                    WorkerBase._revive_db(db)

        WorkerBase._journal_unrecorded(journal_entry, last_error)
        return False

    @staticmethod
    def _revive_db(db) -> None:
        """Reopen *db*'s connection when it has dropped. Never raises."""
        try:
            if db.is_connected():
                return
        except Exception:
            pass  # treat an unanswerable connection as dead
        try:
            db.connect(quiet=True)
            logger.info("Reconnected to the database after a failed send record")
        except Exception as exc:
            logger.warning(f"Reconnect before retrying the send record failed: {exc}")

    @staticmethod
    def _journal_unrecorded(entry: dict, error: Optional[BaseException]) -> None:
        """Append an unrecorded delivery to the journal. Never raises."""
        from shared.paths import get_app_data_dir

        line = {
            "logged_at": datetime.now().isoformat(timespec="seconds"),
            "error": str(error) if error else None,
            **entry,
        }
        try:
            log_dir = get_app_data_dir() / "logs"
            log_dir.mkdir(parents=True, exist_ok=True)
            with open(log_dir / UNRECORDED_SENDS_LOG, "a", encoding="utf-8") as handle:
                handle.write(json.dumps(line, ensure_ascii=False, default=str) + "\n")
        except OSError as exc:
            logger.error(f"Could not journal an unrecorded delivery: {exc}")
        # The Logs tab shows this line: the mark of an unknown outcome translated.
        shown = {**line, "outcome": shown_error(line["outcome"])} if "outcome" in line else line
        logger.error(
            f"⚠️ Message delivered but NOT recorded — journalled to "
            f"logs/{UNRECORDED_SENDS_LOG}: {shown}"
        )


def wait_and_release(worker: QThread, on_released: Optional[Callable[[], None]] = None) -> None:
    """Wire safe disposal of *worker* to its built-in ``QThread.finished``.

    Connect this once, right after constructing the worker and before
    ``start()``. When the thread genuinely finishes (``run()`` has returned),
    the worker is ``wait()``-ed (returns immediately at that point) and then
    *on_released* runs so the owner can drop its reference. Doing the release
    here — rather than inside a custom completion handler — closes the
    "destroyed while still running" window.

    The connected closure keeps *worker* alive until ``finished`` fires, then
    schedules ``deleteLater`` so the C++ object is freed on the event loop
    after the slot returns (no dangling Python wrapper, no leak).

    Args:
        worker: The QThread (or :class:`WorkerBase`) instance.
        on_released: Optional callback invoked on the GUI thread after the
            thread has stopped — typically clears the owner's reference
            (e.g. ``lambda: setattr(self, "_worker", None)``).
    """

    def _dispose() -> None:
        worker.wait(2000)  # returns ~immediately: finished means run() exited
        if on_released is not None:
            try:
                on_released()
            except Exception as exc:  # never let disposal raise into Qt
                logger.warning(f"Worker release callback failed: {exc}")
        worker.deleteLater()

    worker.finished.connect(_dispose)
