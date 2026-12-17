"""The "WZ 2025 + contacts" group of the AI Enricher tab.

The analysis runs as a process of its own
(:mod:`enrichment.wz_classifier.service`) for weeks. This group starts and
stops it through :class:`controllers.wz_service_controller.WZServiceController`
over the companies the tab's shared filter selects, with a budget and a judge
profile, and shows what the process reports. Closing the window or the app
does not stop the analysis.
"""
from __future__ import annotations

import logging
import re
from collections.abc import Callable

from PyQt6.QtCore import QTimer
from PyQt6.QtWidgets import (
    QComboBox,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QPushButton,
    QVBoxLayout,
)

from controllers.wz_service_controller import (
    WZServiceBusy,
    WZServiceController,
    budget_left,
    display_state,
    read_service,
    service_alive,
    unfinished_request,
)
from enrichment.wz_classifier.service import (
    REASON_BUDGET_SPENT,
    REASON_CRAWL_INTERRUPTED,
    REASON_JOBS_HELD,
    REASON_REQUEST_BUDGET_SPENT,
    ServiceNeedsSource,
)
from shared.i18n import tr
from shared.i18n_keys import K
from ui.widgets.no_scroll_spinbox import NoScrollDoubleSpinBox
from ui.widgets.settings_group import save_settings
from workers.async_runner import AsyncRunner

logger = logging.getLogger(__name__)

#: How often the group reads the service state while it is visible.
POLL_MS = 10_000

#: Answers to "continue the unfinished request or start a new one?".
CHOICE_CONTINUE, CHOICE_NEW, CHOICE_CANCEL = "continue", "new", "cancel"
#: Budget left below which continuing a request gets nowhere (the service's
#: own threshold).
MIN_BUDGET_LEFT = 0.01

#: Judge profiles offered (``batch.JUDGE_PROFILES``), with label keys.
PROFILE_LABELS = (
    ("standard", K.enrichment.wz_profile_standard),
    ("short", K.enrichment.wz_profile_short),
)

#: Translation of each ``display_state`` value; others are shown as they are.
_STATE_KEYS = {
    "starting": K.enrichment.wz_state_starting,
    "running": K.enrichment.wz_state_running,
    "stopping": K.enrichment.wz_state_stopping,
    "stopped": K.enrichment.wz_state_stopped,
    "finished": K.enrichment.wz_state_finished,
    "failed": K.enrichment.wz_state_failed,
    "interrupted": K.enrichment.wz_state_interrupted,
    "restarting": K.enrichment.wz_state_restarting,
}


class WZPipelineGroup(QGroupBox):
    """Judge profile, budget, Start / Stop and the state of the WZ analysis.

    Args:
        db_manager: The app's database manager (PostgreSQL).
        config: ``ConfigManager``.
        filter_provider: Returns the shared filter as a dict with
            ``countries``, ``industries``, ``sources`` and ``plz`` lists.
        parent: Optional Qt parent.
    """

    def __init__(self, db_manager, config,
                 filter_provider: Callable[[], dict], parent=None) -> None:
        super().__init__(parent)
        self._db = db_manager
        self._config = config
        self._filter_provider = filter_provider
        self._controller = WZServiceController(db_manager)
        self._service: dict | None = None
        self._runner = AsyncRunner(parent=self)
        self._runner.result.connect(self._on_state)
        self._timer = QTimer(self)
        self._timer.setInterval(POLL_MS)
        self._timer.timeout.connect(self.refresh)
        self._build()
        self.retranslate()

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def set_db(self, db_manager) -> None:
        """Use a new database manager."""
        self._db = db_manager
        self._controller.set_db(db_manager)
        self.refresh()

    def refresh(self) -> None:
        """Read the service state in the background."""
        db = self._db
        self._runner.run(lambda: read_service(db))

    def retranslate(self) -> None:
        """Refresh every translatable text."""
        self.setTitle(tr(K.enrichment.section_wz))
        self._note.setText(tr(K.enrichment.wz_note))
        self._budget_label.setText(tr(K.enrichment.wz_budget))
        self._profile_label.setText(tr(K.enrichment.wz_profile))
        for row, (_name, key) in enumerate(PROFILE_LABELS):
            self._profile.setItemText(row, tr(key))
        self._start_btn.setText(f"▶  {tr(K.enrichment.wz_start_btn)}")
        self._stop_btn.setText(f"■  {tr(K.enrichment.stop_btn)}")
        self._on_state(self._service)

    # ------------------------------------------------------------------
    # Qt events
    # ------------------------------------------------------------------

    def showEvent(self, event) -> None:  # noqa: N802 - Qt override
        """Poll while visible."""
        super().showEvent(event)
        self.refresh()
        self._timer.start()

    def hideEvent(self, event) -> None:  # noqa: N802 - Qt override
        """Stop polling while hidden."""
        self._timer.stop()
        super().hideEvent(event)

    # ------------------------------------------------------------------
    # Construction
    # ------------------------------------------------------------------

    def _build(self) -> None:
        """Lay out the note, status line and the control row."""
        vbox = QVBoxLayout(self)
        vbox.setSpacing(4)
        self._note = QLabel()
        self._note.setWordWrap(True)
        self._note.setStyleSheet("color: gray; font-size: 11px;")
        vbox.addWidget(self._note)
        self._status = QLabel()
        self._status.setWordWrap(True)
        self._status.setStyleSheet("font-size: 11px;")
        vbox.addWidget(self._status)
        vbox.addLayout(self._build_controls())

    def _build_controls(self) -> QHBoxLayout:
        """Profile, budget, Start and Stop."""
        row = QHBoxLayout()
        self._profile_label = QLabel()
        row.addWidget(self._profile_label)
        self._profile = QComboBox()
        for name, _key in PROFILE_LABELS:
            self._profile.addItem("", name)
        wz = self._config.settings.wz
        self._profile.setCurrentIndex(max(0, self._profile.findData(wz.judge_profile)))
        self._profile.currentIndexChanged.connect(lambda _i: self._save_profile())
        row.addWidget(self._profile)
        self._budget_label = QLabel()
        row.addWidget(self._budget_label)
        self._budget = NoScrollDoubleSpinBox()
        self._budget.setRange(0.5, 5_000.0)
        self._budget.setDecimals(2)
        self._budget.setSingleStep(5.0)
        self._budget.setValue(wz.budget_usd)
        row.addWidget(self._budget)
        row.addStretch()
        self._start_btn = QPushButton()
        self._start_btn.setStyleSheet("QPushButton { font-weight: bold; }")
        self._start_btn.clicked.connect(lambda _c: self._on_start())
        row.addWidget(self._start_btn)
        self._stop_btn = QPushButton()
        self._stop_btn.setFixedWidth(90)
        self._stop_btn.setEnabled(False)
        self._stop_btn.clicked.connect(lambda _c: self._on_stop())
        row.addWidget(self._stop_btn)
        return row

    # ------------------------------------------------------------------
    # Start / stop
    # ------------------------------------------------------------------

    def _on_start(self) -> None:
        """Continue an unfinished request, or confirm and start a new one."""
        if service_alive(self._service):
            return
        if unfinished_request(self._service):
            choice = self._ask_continue(self._service)
            if choice == CHOICE_CONTINUE:
                self._resume()
                return
            if choice != CHOICE_NEW:
                return
        self._start_new()

    def _ask_continue(self, service: dict) -> str:
        """Ask whether to continue the unfinished request or start a new one.

        Returns:
            :data:`CHOICE_CONTINUE`, :data:`CHOICE_NEW` or :data:`CHOICE_CANCEL`.
        """
        box = QMessageBox(QMessageBox.Icon.Question,
                          tr(K.enrichment.wz_confirm_title),
                          continue_question(service), parent=self)
        cont = None
        if budget_left(service) >= MIN_BUDGET_LEFT:
            cont = box.addButton(tr(K.enrichment.wz_continue_btn),
                                 QMessageBox.ButtonRole.AcceptRole)
        new = box.addButton(tr(K.enrichment.wz_new_request_btn),
                            QMessageBox.ButtonRole.ActionRole)
        box.addButton(QMessageBox.StandardButton.Cancel)
        box.exec()
        clicked = box.clickedButton()
        if cont is not None and clicked is cont:
            return CHOICE_CONTINUE
        return CHOICE_NEW if clicked is new else CHOICE_CANCEL

    def _resume(self) -> None:
        """Continue the unfinished request: its budget and spending are kept."""
        try:
            self._controller.resume()
        except Exception as exc:  # noqa: BLE001 - shown to the user, logged
            logger.exception("Could not resume the WZ analysis")
            QMessageBox.warning(self, tr(K.enrichment.wz_confirm_title),
                                service_error_text(exc))
            return
        self._start_btn.setEnabled(False)
        self._status.setText(tr(K.enrichment.wz_starting))
        QTimer.singleShot(3000, self.refresh)

    def _start_new(self) -> None:
        """Confirm a new paid request, remember the budget and start the service."""
        from enrichment.wz_classifier.pipeline import app_judge_settings
        from enrichment.wz_classifier.selection import WZSelection

        selection = WZSelection.from_filter(**self._filter_provider())
        budget = float(self._budget.value())
        profile = self._profile.currentData()
        model = app_judge_settings(self._config, profile=profile).describe()
        body = tr(K.enrichment.wz_confirm_body).format(
            selection=selection.describe(), model=model, budget=budget)
        if self._classifier_changed(profile):
            body += "\n\n" + tr(K.enrichment.wz_classifier_changed)
        if unfinished_request(self._service):
            body += "\n\n" + tr(K.enrichment.wz_new_budget_note).format(
                spent=float(self._service.get("spent_usd") or 0))
        reply = QMessageBox.question(
            self, tr(K.enrichment.wz_confirm_title), body,
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No)
        if reply != QMessageBox.StandardButton.Yes:
            return
        self._save_budget(budget)
        try:
            self._controller.start(selection, budget, profile)
        except Exception as exc:  # noqa: BLE001 - shown to the user, logged
            logger.exception("Could not start the WZ analysis")
            QMessageBox.warning(self, tr(K.enrichment.wz_confirm_title),
                                service_error_text(exc))
            return
        self._start_btn.setEnabled(False)
        self._status.setText(tr(K.enrichment.wz_starting))
        QTimer.singleShot(3000, self.refresh)

    def _classifier_changed(self, profile: str) -> bool:
        """Whether *profile* would start another run than the last analysis."""
        from enrichment.wz_classifier.pipeline import app_run_key

        try:
            last = self._controller.last_run_key(self._service)
            return last is not None and last != app_run_key(self._config, profile)
        except Exception as exc:  # noqa: BLE001 - only a hint in the question
            logger.warning(f"Could not compare the classifier with the last run: {exc}")
            return False

    def _on_stop(self) -> None:
        """Ask the service to stop after its current step."""
        try:
            self._controller.stop()
        except Exception as exc:  # noqa: BLE001 - shown to the user, logged
            logger.exception("Could not stop the WZ analysis")
            QMessageBox.warning(self, tr(K.enrichment.wz_confirm_title),
                                service_error_text(exc))
            return
        self._stop_btn.setEnabled(False)
        self._status.setText(tr(K.enrichment.wz_stopping))
        QTimer.singleShot(3000, self.refresh)

    def _save_profile(self) -> None:
        """Remember the chosen judge profile for the next start."""
        self._config.settings.wz.judge_profile = self._profile.currentData()
        save_settings(self, self._config)

    def _save_budget(self, budget: float) -> None:
        """Remember the budget for the next start."""
        self._config.settings.wz.budget_usd = budget
        save_settings(self, self._config)

    # ------------------------------------------------------------------
    # Service state
    # ------------------------------------------------------------------

    def _on_state(self, service: object) -> None:
        """Show the service state and enable what fits it."""
        self._service = service if isinstance(service, dict) else None
        alive = service_alive(self._service)
        stopping = alive and (self._service or {}).get("desired") == "stop"
        self._start_btn.setEnabled(not alive)
        self._profile.setEnabled(not alive)
        self._stop_btn.setEnabled(alive and not stopping)
        self._status.setText(describe_service(self._service))


def describe_service(service: dict | None) -> str:
    """The state line of the WZ analysis for the UI.

    Args:
        service: A ``get_wz_service`` row, or None.

    Returns:
        State, money and the pipeline's counters.
    """
    if not service or service.get("state") in (None, "idle"):
        return tr(K.enrichment.wz_idle)
    state = display_state(service)
    head = tr(K.enrichment.wz_service_state).format(
        state=state_text(state),
        spent=float(service.get("spent_usd") or 0),
        budget=float(service.get("budget_usd") or 0),
        companies=int(service.get("companies_updated") or 0))
    lines = [head]
    snapshot = service.get("snapshot") or {}
    if snapshot.get("phase"):
        lines.append(format_counters(snapshot))
    if snapshot.get("crawl_total"):
        lines.append(tr(K.enrichment.wz_crawling).format(
            done=snapshot.get("crawl_done") or 0, total=snapshot["crawl_total"]))
    if service.get("last_error"):
        lines.append(reason_text(str(service["last_error"])))
    return "\n".join(lines)


#: ``REASON_JOBS_HELD`` with its count captured.
_JOBS_HELD = re.compile(re.escape(REASON_JOBS_HELD).replace(re.escape("{n}"), r"(\d+)"))


def state_text(state: str) -> str:
    """A ``display_state`` value in the UI language.

    Args:
        state: The state, e.g. ``"running"``.

    Returns:
        The translated state; an unknown one as it is.
    """
    return tr(_STATE_KEYS[state]) if state in _STATE_KEYS else state


def service_error_text(exc: BaseException) -> str:
    """A start / resume / stop error for the user, translated when known.

    Args:
        exc: What the controller raised.

    Returns:
        The translated text of a known error, else the error's own text.
    """
    if isinstance(exc, WZServiceBusy):
        return tr(K.enrichment.wz_err_still_running)
    if isinstance(exc, ServiceNeedsSource):
        return tr(K.enrichment.wz_err_needs_source)
    return str(exc)


def reason_text(reason: str) -> str:
    """Why the service stopped (``last_error``), translated when known.

    Args:
        reason: The reason as the service wrote it (English).

    Returns:
        The translated text of a known reason; any other reason (a technical
        error) as it is.
    """
    if reason in (REASON_REQUEST_BUDGET_SPENT, REASON_BUDGET_SPENT):
        return tr(K.enrichment.wz_reason_budget_spent)
    if reason == REASON_CRAWL_INTERRUPTED:
        return tr(K.enrichment.wz_state_interrupted)
    held = _JOBS_HELD.fullmatch(reason)
    if held:
        return tr(K.enrichment.wz_reason_jobs_held).format(
            n=int(held.group(1)))
    return reason


def continue_question(service: dict) -> str:
    """The question Start asks when the last request did not finish.

    Args:
        service: The ``get_wz_service`` row of the unfinished request.

    Returns:
        Its spending against its budget and what each answer means.
    """
    spent = float(service.get("spent_usd") or 0)
    budget = float(service.get("budget_usd") or 0)
    text = tr(K.enrichment.wz_continue_body).format(
        spent=spent, budget=budget,
        companies=int(service.get("companies_updated") or 0))
    if budget_left(service) >= MIN_BUDGET_LEFT:
        text += "\n\n" + tr(K.enrichment.wz_continue_option).format(spent=spent, budget=budget)
    else:
        text += "\n\n" + tr(K.enrichment.wz_continue_spent)
    return text + "\n\n" + tr(K.enrichment.wz_new_request_option)


def format_counters(c: dict) -> str:
    """One line of the pipeline's counters."""
    return tr(K.enrichment.wz_status).format(
        back=(c.get("coded") or 0) + (c.get("refused") or 0),
        tier=c.get("tier") or "-", **{
            key: c.get(key) or 0 for key in (
                "phase", "crawled", "crawled_ok", "junk_sites",
                "judge_submitted", "contacts_read", "companies_updated",
                "spent_usd", "reserved_usd")})
