"""SentHistoryRefresher — re-reads the filter engine's sent history off the GUI thread.

After a send, a release or a block, the filter engine must exclude the
companies that were just mailed. Reading the sent history takes database
round trips, so it runs on a pool thread with a connection of its own
(``WorkerBase.open_own_db``); the result comes back through a Qt signal and is
applied on the GUI thread (``FilterEngine.apply_sent_history``).

Ordering: every request gets a number, and only the newest one counts. Until
it is applied, :meth:`SentHistoryRefresher.when_fresh` holds back actions that
select companies by the filter (the campaign Load), so none of them works from
the history before the send. A result read for an engine that reloaded its
companies meanwhile is not applied; the history is read again for the new
snapshot. A failed read keeps the actions waiting and emits ``failed``: the
owner reloads the whole engine and calls :meth:`SentHistoryRefresher.release`
when that load is done.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any

from PyQt6.QtCore import QObject, pyqtSignal

from workers.async_runner import AsyncRunner
from workers.worker_base import WorkerBase

logger = logging.getLogger(__name__)


def read_sent_history(engine: Any, shared_db: Any) -> Any:
    """Read the engine's sent history on a connection of the calling thread's own.

    Args:
        engine: The ``FilterEngine``; only :meth:`read_sent_history` is called.
        shared_db: The app's ``Database``; only its settings are used.

    Returns:
        The ``SentHistory``, or None before the engine's first load.

    Raises:
        OwnConnectionError: No connection of its own could be opened.
    """
    own = WorkerBase.open_own_db(shared_db)
    try:
        return engine.read_sent_history(own)
    finally:
        own.disconnect()


class SentHistoryRefresher(QObject):
    """Re-read and apply the filter engine's sent history without blocking the GUI.

    Lives on the GUI thread; the read runs on the ``AsyncRunner``'s pool.

    Args:
        engine: The app's ``FilterEngine``.
        current_db: Returns the app's ``Database`` now; a read opens its own
            connection from it (after a reconnect, the new one).
        parent: Optional Qt parent.
        runner: The runner for the reads (tests pass a stand-in).

    Signals:
        applied(): A fresh history is in the engine; refresh what shows counts.
        failed(str): The newest read failed (reason); the engine keeps the
            old history and waiting actions stay held until :meth:`release`.
        idle(): Nothing is pending any more (after the held actions ran);
            the owner hides its busy indicator.
    """

    applied = pyqtSignal()
    failed = pyqtSignal(str)
    idle = pyqtSignal()

    def __init__(self, engine: Any, current_db: Callable[[], Any],
                 parent: QObject | None = None, runner: Any = None) -> None:
        super().__init__(parent)
        self._engine = engine
        self._current_db = current_db
        self._runner = runner if runner is not None else AsyncRunner(parent=self)
        self._runner.result.connect(self._on_read)
        self._requests = 0
        self._pending = False
        # Held actions by kind: a later one of the same kind replaces it.
        self._waiting: dict[str, Callable[[], None]] = {}

    @property
    def requests(self) -> int:
        """How many reads were requested so far (each newer than the last)."""
        return self._requests

    def is_pending(self) -> bool:
        """True from a request until its history is applied or :meth:`release`."""
        return self._pending

    def request(self) -> None:
        """Read the sent history again; the newest request wins."""
        self._requests += 1
        self._pending = True
        number, engine, shared_db = self._requests, self._engine, self._current_db()
        self._runner.run(lambda: self._read(number, engine, shared_db))

    def when_fresh(self, kind: str, action: Callable[[], None]) -> bool:
        """Hold *action* back while a read is pending; one per *kind*, the last one wins.

        Args:
            kind: What the action does (``"email_load"``, ``"discovery"``,
                ``"review_groups"``); a second click of the same kind replaces
                the first, so it runs once with the latest arguments.
            action: Runs once the newest history is applied (or on :meth:`release`).

        Returns:
            True when it was held back; False when nothing is pending and the
            caller goes on now.
        """
        if not self._pending:
            return False
        self._waiting[kind] = action
        return True

    def release(self) -> None:
        """End the wait: the engine's history is as fresh as it gets; run held actions.

        Every held action runs; one that raises is logged and does not keep
        the others (or ``idle``) from coming.
        """
        self._pending = False
        waiting, self._waiting = self._waiting, {}
        try:
            for action in waiting.values():
                try:
                    action()
                except Exception:  # noqa: BLE001 - logged; the other held actions still run
                    logger.exception("A Load held for the sent history failed")
        finally:
            self.idle.emit()

    @staticmethod
    def _read(number: int, engine: Any, shared_db: Any) -> tuple[int, Any, str]:
        """Pool thread: the read, with any failure turned into a reason."""
        try:
            return number, read_sent_history(engine, shared_db), ""
        except Exception as exc:  # noqa: BLE001 - delivered as `failed`, the owner reloads
            logger.warning(f"Sent history not read: {exc}")
            return number, None, str(exc) or type(exc).__name__

    def _on_read(self, outcome: tuple[int, Any, str]) -> None:
        """GUI thread: apply the newest result, read again if it is stale."""
        number, history, error = outcome
        if number != self._requests:
            return  # a newer request is on its way
        if error:
            self.failed.emit(error)
        elif history is None:
            self.release()  # no snapshot yet: its full load reads the history
        elif self._engine.apply_sent_history(history):
            self.applied.emit()
            self.release()
        else:
            self.request()  # the engine reloaded meanwhile
