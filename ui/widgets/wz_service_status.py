"""Status-bar label of the WZ analysis, and the offer to resume it.

The analysis runs as a process of its own for weeks
(:mod:`enrichment.wz_classifier.service`). The main window shows its state
here whether or not the DB Tools window is open, reading it every
:data:`POLL_MS` off the GUI thread. On the first read after the app starts,
an analysis that was asked to run but has no process (the PC restarted, its
window was closed, it failed) is offered for resuming.
"""
from __future__ import annotations

import logging
import time
from collections.abc import Callable

from PyQt6.QtCore import QTimer, pyqtSignal
from PyQt6.QtWidgets import QLabel, QMessageBox

from controllers.wz_service_controller import (
    WZServiceController,
    display_state,
    offer_resume,
    read_service,
    service_alive,
)
from shared.i18n import tr
from shared.i18n_keys import K
from ui.widgets.wz_pipeline_group import service_error_text, state_text
from workers.async_runner import AsyncRunner

logger = logging.getLogger(__name__)

#: How often the main window reads the service state.
POLL_MS = 30_000
#: Delay of the first read after the app starts.
FIRST_READ_MS = 3_000
#: A read older than this no longer tells whether the analysis runs.
STALE_MS = 3 * POLL_MS


class WZServiceStatus(QLabel):
    """Shows the WZ analysis in the status bar; hidden when there is none.

    Signals:
        state_read(dict): Every service row read (for listeners such as the
            campaign-data refresh).

    Args:
        db_provider: Returns the app's current database manager.
        window: Parent window for the resume question.
    """

    state_read = pyqtSignal(dict)

    def __init__(self, db_provider: Callable[[], object], window) -> None:
        super().__init__(window)
        self._db_provider = db_provider
        self._window = window
        self._asked_resume = False
        # What the last read said, and when (monotonic seconds; None before).
        self._alive = False
        self._read_at: float | None = None
        self._runner = AsyncRunner(parent=self)
        self._runner.result.connect(self._on_state)
        self._timer = QTimer(self)
        self._timer.setInterval(POLL_MS)
        self._timer.timeout.connect(self.refresh)
        self.setStyleSheet("font-size: 11px; padding: 0 6px;")
        self.hide()

    def start(self) -> None:
        """Start polling; the first read comes shortly after the app starts."""
        self._timer.start()
        QTimer.singleShot(FIRST_READ_MS, self.refresh)

    def is_service_alive(self) -> bool:
        """Whether the analysis runs, as far as a recent read says.

        Every read counts: one that failed, found no row or an idle one says
        no. A read older than ``STALE_MS`` says nothing, so a database that
        went away while the analysis ran does not lock the switch for good.
        """
        if self._read_at is None or (time.monotonic() - self._read_at) * 1000 > STALE_MS:
            return False
        return self._alive

    def refresh(self) -> None:
        """Read the service state in the background."""
        db = self._db_provider()
        if db is None:
            self._alive = False
            self.hide()
            return
        self._runner.run(lambda: read_service(db))

    def _on_state(self, service: object) -> None:
        """Show the state; offer to resume once per app start."""
        self._read_at = time.monotonic()
        self._alive = isinstance(service, dict) and service_alive(service)
        if not isinstance(service, dict) or service.get("state") in (None, "idle"):
            self.hide()
            return
        self.setText(indicator_text(service))
        self.show()
        self.state_read.emit(service)
        if not self._asked_resume:
            self._asked_resume = True
            if offer_resume(service):
                self._ask_resume(service)

    def _ask_resume(self, service: dict) -> None:
        """Ask whether to continue an interrupted analysis, and do it."""
        body = tr(K.enrichment.wz_resume_body).format(
            companies=int(service.get("companies_updated") or 0),
            spent=float(service.get("spent_usd") or 0),
            budget=float(service.get("budget_usd") or 0))
        reply = QMessageBox.question(
            self._window, tr(K.enrichment.wz_resume_title), body,
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No)
        controller = WZServiceController(self._db_provider())
        try:
            if reply == QMessageBox.StandardButton.Yes:
                controller.resume()
            else:
                controller.stop()
        except Exception as exc:  # noqa: BLE001 - shown to the user, logged
            logger.exception("Could not resume or stop the WZ analysis")
            QMessageBox.warning(self._window,
                                tr(K.enrichment.wz_resume_title),
                                service_error_text(exc))
        QTimer.singleShot(FIRST_READ_MS, self.refresh)


def indicator_text(service: dict) -> str:
    """The short status-bar text of a service row."""
    state = display_state(service)
    return tr(K.enrichment.wz_indicator).format(
        state=state_text(state),
        companies=int(service.get("companies_updated") or 0))
