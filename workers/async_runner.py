"""AsyncRunner — lightweight fire-and-forget background task runner.

Runs any callable in a QThread and emits the result on the main thread via
a signal.  Designed for short-lived DB queries that should not block the UI.

Usage::

    runner = AsyncRunner(parent=self)
    runner.result.connect(self._on_stats_ready)
    runner.run(lambda: stats_controller.get_sent_statistics())
"""

from __future__ import annotations

import logging
from typing import Any, Callable

from PyQt6.QtCore import QObject, QRunnable, QThreadPool, pyqtBoundSignal, pyqtSignal

logger = logging.getLogger(__name__)


class _Runnable(QRunnable):
    """QRunnable wrapper — calls *fn* and delivers the result via *result_signal*."""

    def __init__(self, fn: Callable[[], Any], result_signal: pyqtBoundSignal) -> None:
        super().__init__()
        self._fn = fn
        self._result_signal = result_signal
        self.setAutoDelete(True)

    def run(self) -> None:
        try:
            value = self._fn()
            self._result_signal.emit(value)
        except Exception as exc:
            logger.warning(f"AsyncRunner task failed: {exc}")


class AsyncRunner(QObject):
    """Fire a callable off the main thread; receive the result via ``result`` signal.

    All calls share the application-wide QThreadPool so no extra threads are
    created.  If a new call arrives before the previous one finishes, the old
    result is simply superseded — no queue piles up.

    Args:
        parent: Qt parent for lifetime management.
    """

    result = pyqtSignal(object)

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        pool = QThreadPool.globalInstance()
        # PyQt6 types it Optional; Qt always has a global pool.
        assert pool is not None, "QThreadPool.globalInstance() returned None"
        self._pool = pool

    def run(self, fn: Callable[[], Any]) -> None:
        """Submit *fn* to the thread pool.  Result arrives via ``result`` signal."""
        self._pool.start(_Runnable(fn, self.result))
