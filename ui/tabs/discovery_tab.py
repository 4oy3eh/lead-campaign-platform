"""DB Tools — Discovery tab (AI market research).

One screen, three stacked sections:

  Search   — product query + how many suppliers, Start / Stop.
  Progress — phase label, progress bar, live log.
  Review   — per-run result table with the exclude / delete / hand-off actions.

The tab holds no pipeline logic: it forwards user intent to
:class:`~controllers.discovery_controller.DiscoveryController` and renders what
comes back over signals.
"""
from __future__ import annotations

import logging
from typing import Optional

from PyQt6.QtCore import Qt, pyqtSignal
from PyQt6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QSizePolicy,
    QTableWidgetItem,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from controllers.discovery_controller import DiscoveryController
from shared.i18n import tr
from shared.i18n_keys import K
from ui.widgets.copyable_table import CopyableTableWidget
from ui.widgets.no_scroll_spinbox import NoScrollSpinBox

logger = logging.getLogger(__name__)


# Column layout of the review table.
_COL_APPROVED = 0
_COL_NAME = 1
_COL_DOMAIN = 2
_COL_STATUS = 3
_COL_EMAIL = 4
_COL_CEO = 5
_COL_INDUSTRY = 6
_COL_FORM = 7
_COLUMN_COUNT = 8

#: Hidden per-row payload on the tick column: sorts in-batch rows above
#: rejected ones and keeps each group in pipeline order. Enabling sorting makes
#: Qt apply the column-0 indicator immediately, so this doubles as the table's
#: natural default order instead of letting rejected rows float to the top.
_ROLE_SORT = Qt.ItemDataRole.UserRole + 2


class _SortableItem(QTableWidgetItem):
    """Table cell that sorts on a stored number instead of its text."""

    def __lt__(self, other: QTableWidgetItem) -> bool:
        """Order by the numeric sort key, falling back to text comparison."""
        mine = self.data(_ROLE_SORT)
        theirs = other.data(_ROLE_SORT)
        if mine is not None and theirs is not None:
            return float(mine) < float(theirs)
        return super().__lt__(other)


# Phase key → (label key, fallback) for the progress line.
_PHASE_LABELS = {
    "refine": K.discovery.phase_refine,
    "search": K.discovery.phase_search,
    "fetch": K.discovery.phase_fetch,
    "topup": K.discovery.phase_topup,
    "save": K.discovery.phase_save,
    "enrich": K.discovery.phase_enrich,
    "idle": K.discovery.phase_idle,
}


class DiscoveryTab(QWidget):
    """Discovery UI: run a market-research query, review it, hand it to a campaign.

    Signals:
        db_changed: The DB was modified (companies added or removed).
        load_into_campaign(list): Approved company IDs the user wants loaded
            into the email campaign.
    """

    db_changed = pyqtSignal()
    load_into_campaign = pyqtSignal(list)

    def __init__(
        self,
        db_manager,
        config,
        profile_id: Optional[str] = None,
        parent: Optional[QWidget] = None,
    ) -> None:
        """Build the tab.

        Args:
            db_manager: Connected DB manager.
            config: Application ConfigManager instance.
            profile_id: Active profile UUID, stored on each run.
            parent: Optional parent widget.
        """
        super().__init__(parent)
        self._config = config
        self._profile_id = profile_id
        self._controller = DiscoveryController(db_manager, config)
        self._rows: list[dict] = []

        self._build_ui()
        self._wire_controller()
        self.refresh_runs()

    # ------------------------------------------------------------------
    # Construction
    # ------------------------------------------------------------------

    def _build_ui(self) -> None:
        """Assemble the three sections."""
        outer = QVBoxLayout(self)
        outer.setContentsMargins(10, 10, 10, 10)
        outer.setSpacing(8)
        outer.addWidget(self._build_search_group())
        outer.addWidget(self._build_progress_group())
        # The review table is what the user works in, so it gets all the spare
        # height; the log above it stays a fixed, compact strip.
        outer.addWidget(self._build_review_group(), stretch=1)

    def _build_search_group(self) -> QGroupBox:
        """Build the query + count + controls section."""
        self._search_group = QGroupBox()
        layout = QVBoxLayout(self._search_group)
        layout.setSpacing(6)

        query_row = QHBoxLayout()
        self._query_label = QLabel()
        self._query_input = QLineEdit()
        # Both senders pass their own argument (returnPressed none, clicked a
        # bool); the lambda keeps them off the refined_query parameter.
        self._query_input.returnPressed.connect(lambda: self._on_start())
        query_row.addWidget(self._query_label)
        query_row.addWidget(self._query_input, stretch=1)
        layout.addLayout(query_row)

        controls_row = QHBoxLayout()
        self._count_label = QLabel()
        self._count_spin = NoScrollSpinBox()
        self._count_spin.setRange(1, 200)
        self._count_spin.setValue(20)
        self._count_spin.setFixedWidth(70)
        controls_row.addWidget(self._count_label)
        controls_row.addWidget(self._count_spin)
        controls_row.addSpacing(16)

        self._enrich_check = QCheckBox()
        self._enrich_check.setChecked(True)
        controls_row.addWidget(self._enrich_check)
        controls_row.addStretch()

        self._start_btn = QPushButton()
        self._start_btn.setMinimumWidth(120)
        self._start_btn.setStyleSheet("QPushButton { font-weight: bold; }")
        self._start_btn.clicked.connect(lambda: self._on_start())
        self._stop_btn = QPushButton()
        self._stop_btn.setMinimumWidth(90)
        self._stop_btn.setEnabled(False)
        self._stop_btn.clicked.connect(self._controller.stop)
        controls_row.addWidget(self._start_btn)
        controls_row.addWidget(self._stop_btn)
        layout.addLayout(controls_row)

        self._hint_label = QLabel()
        self._hint_label.setStyleSheet("color: #888; font-size: 11px;")
        self._hint_label.setWordWrap(True)
        layout.addWidget(self._hint_label)

        return self._search_group

    def _build_progress_group(self) -> QGroupBox:
        """Build the phase label, progress bar and log section."""
        self._progress_group = QGroupBox()
        layout = QVBoxLayout(self._progress_group)
        layout.setSpacing(6)

        status_row = QHBoxLayout()
        self._phase_label = QLabel()
        self._progress_bar = QProgressBar()
        self._progress_bar.setTextVisible(True)
        self._progress_bar.setFormat("%v / %m")
        self._progress_bar.setRange(0, 100)
        self._progress_bar.setValue(0)
        status_row.addWidget(self._phase_label)
        status_row.addWidget(self._progress_bar, stretch=1)
        layout.addLayout(status_row)

        self._log = QTextEdit()
        self._log.setReadOnly(True)
        # Fixed strip, not an expanding pane: an empty log used to claim half
        # the window and squeeze the review table down to a few visible rows.
        self._log.setFixedHeight(120)
        self._log.setStyleSheet("font-family: monospace; font-size: 12px;")
        layout.addWidget(self._log)

        self._progress_group.setSizePolicy(
            QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed
        )
        return self._progress_group

    def _build_review_group(self) -> QGroupBox:
        """Build the run selector, result table and review actions."""
        self._review_group = QGroupBox()
        layout = QVBoxLayout(self._review_group)
        layout.setSpacing(6)

        selector_row = QHBoxLayout()
        self._run_label = QLabel()
        self._run_combo = QComboBox()
        self._run_combo.setMinimumWidth(320)
        self._run_combo.currentIndexChanged.connect(self._on_run_selected)
        self._refresh_btn = QPushButton()
        self._refresh_btn.clicked.connect(self.refresh_runs)
        selector_row.addWidget(self._run_label)
        selector_row.addWidget(self._run_combo, stretch=1)
        selector_row.addWidget(self._refresh_btn)
        layout.addLayout(selector_row)

        self._table = CopyableTableWidget(0, _COLUMN_COUNT)
        self._table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self._table.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self._table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self._table.verticalHeader().setVisible(False)
        self._table.setAlternatingRowColors(True)
        self._table.setSortingEnabled(True)
        header = self._table.horizontalHeader()
        header.setSectionResizeMode(_COL_NAME, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(_COL_DOMAIN, QHeaderView.ResizeMode.Stretch)
        # Toggling happens by clicking the tick, which is where a user reaches
        # first; when several rows are selected the click applies to all of
        # them, so a batch is fixed in one gesture instead of row by row.
        self._table.cellClicked.connect(self._on_cell_clicked)
        layout.addWidget(self._table, stretch=1)

        hint = QLabel()
        hint.setStyleSheet("color: #888; font-size: 11px;")
        hint.setWordWrap(True)
        self._table_hint = hint
        layout.addWidget(hint)

        self._summary_label = QLabel()
        self._summary_label.setWordWrap(True)
        layout.addWidget(self._summary_label)

        actions_row = QHBoxLayout()
        self._delete_btn = QPushButton()
        self._delete_btn.clicked.connect(self._on_delete_selected)
        self._cleanup_btn = QPushButton()
        self._cleanup_btn.clicked.connect(self._on_cleanup_junk)
        self._load_btn = QPushButton()
        self._load_btn.setStyleSheet("QPushButton { font-weight: bold; }")
        self._load_btn.clicked.connect(self._on_load_into_campaign)

        actions_row.addWidget(self._delete_btn)
        actions_row.addWidget(self._cleanup_btn)
        actions_row.addStretch()
        actions_row.addWidget(self._load_btn)
        layout.addLayout(actions_row)

        self.retranslate()
        return self._review_group

    def _wire_controller(self) -> None:
        """Connect every controller signal to its handler."""
        self._controller.log_line.connect(self._append_log)
        self._controller.phase_changed.connect(self._on_phase_changed)
        self._controller.progress.connect(self._on_progress)
        self._controller.needs_refinement.connect(self._on_needs_refinement)
        self._controller.run_finished.connect(self._on_run_finished)
        self._controller.enrichment_finished.connect(self._on_enrichment_finished)
        self._controller.busy_changed.connect(self._on_busy_changed)
        self._controller.error_occurred.connect(self._on_error)

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def is_busy(self) -> bool:
        """True while a discovery run or its enrichment runs."""
        return self._controller.is_busy

    def set_db(self, db_manager) -> None:
        """Propagate a new DB connection.

        Args:
            db_manager: New connected manager.
        """
        self._controller.set_db(db_manager)
        self.refresh_runs()

    def set_profile_id(self, profile_id: Optional[str]) -> None:
        """Update the profile UUID stamped on new runs.

        Args:
            profile_id: Active profile UUID.
        """
        self._profile_id = profile_id

    def refresh_runs(self) -> None:
        """Reload the run selector, keeping the current selection when possible."""
        previous = self._run_combo.currentData()
        self._run_combo.blockSignals(True)
        self._run_combo.clear()
        for run in self._controller.get_runs():
            created = run.get("created_at")
            stamp = created.strftime("%Y-%m-%d %H:%M") if created else "—"
            label = (
                f"#{run['id']}  {stamp}  ·  {run.get('refined_query') or run.get('query')}"
                f"  ({run.get('saved_count', 0)}+{run.get('existing_count', 0)}"
                f"/{run.get('requested_count', 0)})"
            )
            self._run_combo.addItem(label, run["id"])
        self._run_combo.blockSignals(False)

        if previous is not None:
            index = self._run_combo.findData(previous)
            if index >= 0:
                self._run_combo.setCurrentIndex(index)
        self._on_run_selected()

    # ------------------------------------------------------------------
    # Run control
    # ------------------------------------------------------------------

    def _on_start(self, refined_query: Optional[str] = None) -> None:
        """[Signal: Start clicked] Validate input and launch a run.

        Args:
            refined_query: Set when resuming after the user answered a
                clarifying question — skips the refinement step.
        """
        query = self._query_input.text().strip()
        if not query:
            QMessageBox.information(
                self,
                tr(K.discovery.title),
                tr(K.discovery.err_empty_query),
            )
            return

        self._log.clear()
        self._progress_bar.setValue(0)
        started = self._controller.start_run(
            query=query,
            count=self._count_spin.value(),
            profile_id=self._profile_id,
            refined_query=refined_query,
            auto_enrich=self._enrich_check.isChecked(),
        )
        if not started:
            self._on_busy_changed(False)

    def _on_needs_refinement(self, question: str, suggestions: list) -> None:
        """[Signal: needs_refinement] Ask the user to sharpen the query.

        The model's suggestions are offered as an editable choice — the query
        is never rewritten without the user seeing it.

        Args:
            question: Clarifying question from the model.
            suggestions: Ready-to-use refined queries.
        """
        options = list(suggestions) or [self._query_input.text().strip()]
        choice, accepted = QInputDialog.getItem(
            self,
            tr(K.discovery.refine_title),
            question or tr(K.discovery.refine_prompt),
            options,
            0,
            True,
        )
        if not accepted or not choice.strip():
            self._append_log(tr(K.discovery.refine_cancelled))
            self._on_busy_changed(False)
            return

        self._query_input.setText(choice.strip())
        self._on_start(refined_query=choice.strip())

    def _on_run_finished(self, stats: dict) -> None:
        """[Signal: run_finished] Refresh the review list for the new run.

        Args:
            stats: Terminal stats from the discovery worker.
        """
        if stats.get("error"):
            self._append_log(f"❌ {stats['error']}")
        if stats.get("saved") or stats.get("existing"):
            self.db_changed.emit()
        self.refresh_runs()
        run_id = stats.get("run_id")
        if run_id:
            index = self._run_combo.findData(run_id)
            if index >= 0:
                self._run_combo.setCurrentIndex(index)

    def _on_enrichment_finished(self, _stats: dict) -> None:
        """[Signal: enrichment_finished] Re-render the table with enriched data."""
        self._append_log(tr(K.discovery.enrich_done))
        self.db_changed.emit()
        self._on_run_selected()

    def _on_busy_changed(self, busy: bool) -> None:
        """[Signal: busy_changed] Lock the input controls while a run is active.

        Args:
            busy: True while a worker runs.
        """
        self._start_btn.setEnabled(not busy)
        self._stop_btn.setEnabled(busy)
        self._query_input.setEnabled(not busy)
        self._count_spin.setEnabled(not busy)
        self._enrich_check.setEnabled(not busy)

    def _on_phase_changed(self, phase: str) -> None:
        """[Signal: phase_changed] Update the phase label.

        Args:
            phase: Phase key from the controller.
        """
        self._phase_label.setText(tr(_PHASE_LABELS.get(phase, K.discovery.phase_idle)))

    def _on_progress(self, done: int, total: int) -> None:
        """[Signal: progress] Update the progress bar.

        Args:
            done: Completed items.
            total: Total items.
        """
        self._progress_bar.setRange(0, max(1, total))
        self._progress_bar.setValue(done)

    def _on_error(self, message: str) -> None:
        """[Signal: error_occurred] Surface a controller error.

        Args:
            message: Error text.
        """
        self._append_log(f"❌ {message}")
        QMessageBox.warning(self, tr(K.discovery.title), message)

    def _append_log(self, line: str) -> None:
        """Append a line to the log view and keep it scrolled to the bottom.

        Args:
            line: Text to append.
        """
        self._log.append(line)
        self._log.verticalScrollBar().setValue(
            self._log.verticalScrollBar().maximum()
        )

    # ------------------------------------------------------------------
    # Review table
    # ------------------------------------------------------------------

    def _on_run_selected(self) -> None:
        """[Signal: run selector changed] Load and render the run's candidates."""
        run_id = self._run_combo.currentData()
        self._rows = self._controller.get_candidates(run_id) if run_id else []
        self._render_table()

    def _render_table(self) -> None:
        """Fill the table from ``self._rows`` and refresh the summary line."""
        # Sorting must be off while filling, otherwise rows reshuffle between
        # setItem calls and cells land in the wrong row.
        self._table.setSortingEnabled(False)
        self._table.setRowCount(len(self._rows))
        for row, candidate in enumerate(self._rows):
            self._fill_row(row, candidate)
        self._table.setSortingEnabled(True)
        # Explicit, so the default order does not depend on whatever sort
        # indicator the header happens to start with.
        self._table.sortItems(_COL_APPROVED, Qt.SortOrder.AscendingOrder)
        self._table.resizeColumnsToContents()
        self._table.horizontalHeader().setSectionResizeMode(
            _COL_NAME, QHeaderView.ResizeMode.Stretch
        )
        self._table.horizontalHeader().setSectionResizeMode(
            _COL_DOMAIN, QHeaderView.ResizeMode.Stretch
        )
        self._update_summary()

    def _fill_row(self, row: int, candidate: dict) -> None:
        """Render one candidate into table row *row*.

        Args:
            row: Table row index.
            candidate: Candidate dict from the controller.
        """
        in_batch = bool(candidate.get("company_id"))
        approved = bool(candidate.get("approved")) and in_batch

        flag = _SortableItem()
        flag.setData(Qt.ItemDataRole.UserRole, candidate.get("id"))
        # In-batch rows first, each group in the order the pipeline produced.
        flag.setData(
            _ROLE_SORT,
            (0 if in_batch else 1) * 1_000_000_000 + int(candidate.get("id") or 0),
        )
        if in_batch:
            # A real checkbox, but not user-checkable: Qt's own toggle would
            # fire per row and fight the multi-select handling in
            # _on_cell_clicked, which owns the semantics.
            flag.setFlags(flag.flags() & ~Qt.ItemFlag.ItemIsUserCheckable)
            flag.setCheckState(
                Qt.CheckState.Checked if approved else Qt.CheckState.Unchecked
            )
            flag.setToolTip(tr(K.discovery.toggle_tip))
        else:
            flag.setText("—")
            flag.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            flag.setToolTip(candidate.get("reject_reason") or "")
        self._table.setItem(row, _COL_APPROVED, flag)

        # Show the name the campaign will actually use. For a domain the
        # database already knew, discovery links to that row instead of
        # inserting a duplicate — and its name is often nothing like the one
        # the model returned ("Mercedes-Benz" for autohaus-lindemeyer.example). Showing
        # only the discovered name made a correctly linked company look missing.
        found_as = candidate.get("name") or ""
        db_name = candidate.get("company_name") or ""
        display = db_name if (in_batch and db_name) else found_as
        name_item = QTableWidgetItem(display)
        if db_name and found_as and db_name != found_as:
            name_item.setText(f"{display}  ·  ({found_as})")
            name_item.setToolTip(tr(K.discovery.name_differs).format(db=db_name, found=found_as))
        self._table.setItem(row, _COL_NAME, name_item)
        self._table.setItem(row, _COL_DOMAIN, QTableWidgetItem(candidate.get("domain") or ""))

        status = QTableWidgetItem(self._status_text(candidate))
        if candidate.get("reject_reason"):
            status.setToolTip(candidate["reject_reason"])
        self._table.setItem(row, _COL_STATUS, status)

        email = candidate.get("email")
        # No email after enrichment is the single most useful signal in this
        # table: such a company cannot enter an email campaign at all.
        email_item = QTableWidgetItem(
            email if email
            else ("⚠ " + tr(K.discovery.no_email) if in_batch else "")
        )
        self._table.setItem(row, _COL_EMAIL, email_item)

        self._table.setItem(row, _COL_CEO, QTableWidgetItem(candidate.get("ceo_name") or ""))
        self._table.setItem(
            row, _COL_INDUSTRY, QTableWidgetItem(candidate.get("industry_ai_category") or "")
        )

        # A captcha-protected form cannot be submitted automatically, so it is
        # shown as its own state rather than a plain tick.
        form_status = candidate.get("form_status")
        form_label = {
            "ready": "✓",
            "captcha": "⚠ " + tr(K.discovery.form_captcha),
        }.get(form_status, "")
        form_item = QTableWidgetItem(form_label)
        form_item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
        if form_status:
            form_item.setToolTip(str(form_status))
        self._table.setItem(row, _COL_FORM, form_item)

    @staticmethod
    def _status_text(candidate: dict) -> str:
        """Return the human-readable status for a candidate.

        Args:
            candidate: Candidate dict.
        """
        status = candidate.get("status") or ""
        labels = {
            "saved": tr(K.discovery.status_saved),
            "existing": tr(K.discovery.status_existing),
            "dead_url": tr(K.discovery.status_dead),
            "denylisted": tr(K.discovery.status_denylisted),
            "duplicate": tr(K.discovery.status_duplicate),
            "overflow": tr(K.discovery.status_overflow),
            "deleted": tr(K.discovery.status_deleted),
        }
        return labels.get(status, status)

    def _update_summary(self) -> None:
        """Recompute the summary line under the table."""
        in_batch = [r for r in self._rows if r.get("company_id")]
        approved = [r for r in in_batch if r.get("approved")]
        no_email = [r for r in approved if not r.get("email")]
        junk = [r for r in self._rows if DiscoveryController.is_junk(r)]

        parts = [
            tr(K.discovery.summary_approved).format(n=len(approved)),
            tr(K.discovery.summary_total).format(n=len(in_batch)),
        ]
        if no_email:
            parts.append(
                "⚠ " + tr(K.discovery.summary_no_email).format(n=len(no_email))
            )
        if junk:
            parts.append(
                tr(K.discovery.summary_junk).format(n=len(junk))
            )
        self._summary_label.setText("   ·   ".join(parts))

    def _candidate_at(self, row: int) -> Optional[dict]:
        """Return the candidate shown in table row *row*.

        Resolved through the candidate id stored on the row rather than by
        position: the table is sortable, so row order and ``self._rows`` order
        drift apart as soon as the user clicks a header.

        Args:
            row: Table row index.
        """
        item = self._table.item(row, _COL_APPROVED)
        if item is None:
            return None
        candidate_id = item.data(Qt.ItemDataRole.UserRole)
        return next((c for c in self._rows if c["id"] == candidate_id), None)

    def _selected_candidates(self) -> list[dict]:
        """Return the candidate dicts behind the currently selected rows."""
        rows = {i.row() for i in self._table.selectedIndexes()}
        found = (self._candidate_at(r) for r in sorted(rows))
        return [c for c in found if c is not None]

    # ------------------------------------------------------------------
    # Review actions
    # ------------------------------------------------------------------

    def _on_cell_clicked(self, row: int, column: int) -> None:
        """[Signal: cellClicked] Toggle approval when the tick column is hit.

        Clicking the tick of a row inside a multi-row selection applies the new
        value to the whole selection, so a batch is corrected in one gesture.
        Clicking outside the selection acts on that row alone, which is what a
        click on an unselected row is normally expected to mean.

        Args:
            row: Clicked row.
            column: Clicked column.
        """
        if column != _COL_APPROVED:
            return

        clicked = self._candidate_at(row)
        if clicked is None or not clicked.get("company_id"):
            # Rejected candidates were never in the batch — nothing to toggle.
            return

        selected = self._selected_candidates()
        selected_ids = {c["id"] for c in selected}
        targets = selected if clicked["id"] in selected_ids else [clicked]
        targets = [c for c in targets if c.get("company_id")]
        if not targets:
            return

        # One click means one outcome for the whole batch: flip relative to the
        # row that was actually clicked, rather than per-row, so a mixed
        # selection ends up uniform instead of inverted.
        new_value = not clicked.get("approved")
        if self._controller.set_approved([c["id"] for c in targets], new_value):
            self._on_run_selected()

    def _on_delete_selected(self) -> None:
        """[Signal: Delete clicked] Hard-delete the selected junk candidates.

        Only candidates that failed the pipeline or came back empty from
        enrichment may be deleted — anything else is a judgement call the user
        should make with "exclude from batch" instead.
        """
        selected = self._selected_candidates()
        if not selected:
            return

        deletable = [c for c in selected if DiscoveryController.is_junk(c)]
        if not deletable:
            QMessageBox.information(
                self,
                tr(K.discovery.title),
                tr(K.discovery.delete_not_junk),
            )
            return

        confirm = QMessageBox.question(
            self,
            tr(K.discovery.delete_title),
            tr(K.discovery.delete_confirm).format(n=len(deletable)),
        )
        if confirm != QMessageBox.StandardButton.Yes:
            return

        result = self._controller.delete_candidates([c["id"] for c in deletable])
        self._append_log(
            tr(K.discovery.delete_result).format(
                d=result.get("deleted", 0), k=result.get("kept", 0)
            )
        )
        if result.get("deleted"):
            self.db_changed.emit()
        self._on_run_selected()

    def _on_cleanup_junk(self) -> None:
        """[Signal: Clean up clicked] Select every removable row, then delete."""
        junk = [c for c in self._rows if DiscoveryController.is_junk(c)]
        if not junk:
            QMessageBox.information(
                self,
                tr(K.discovery.title),
                tr(K.discovery.cleanup_none),
            )
            return

        confirm = QMessageBox.question(
            self,
            tr(K.discovery.delete_title),
            tr(K.discovery.cleanup_confirm).format(n=len(junk)),
        )
        if confirm != QMessageBox.StandardButton.Yes:
            return

        result = self._controller.delete_candidates([c["id"] for c in junk])
        self._append_log(
            tr(K.discovery.delete_result).format(
                d=result.get("deleted", 0), k=result.get("kept", 0)
            )
        )
        if result.get("deleted"):
            self.db_changed.emit()
        self._on_run_selected()

    def _on_load_into_campaign(self) -> None:
        """[Signal: Load clicked] Hand the approved company IDs to the campaign."""
        run_id = self._run_combo.currentData()
        if not run_id:
            return
        company_ids = self._controller.approved_company_ids(run_id)
        if not company_ids:
            QMessageBox.information(
                self,
                tr(K.discovery.title),
                tr(K.discovery.load_none),
            )
            return
        self.load_into_campaign.emit(company_ids)

    # ------------------------------------------------------------------
    # i18n
    # ------------------------------------------------------------------

    def retranslate(self) -> None:
        """Apply the current language to every visible string."""
        self._search_group.setTitle(tr(K.discovery.search_group))
        self._query_label.setText(tr(K.discovery.query))
        self._query_input.setPlaceholderText(
            tr(K.discovery.query_ph)
        )
        self._count_label.setText(tr(K.discovery.count))
        self._enrich_check.setText(
            tr(K.discovery.auto_enrich)
        )
        self._start_btn.setText(f"▶  {tr(K.discovery.start_btn)}")
        self._stop_btn.setText(f"■  {tr(K.enrichment.stop_btn)}")
        self._hint_label.setText(
            tr(K.discovery.hint)
        )

        self._progress_group.setTitle(tr(K.discovery.progress_group))
        self._phase_label.setText(tr(K.discovery.phase_idle))

        self._review_group.setTitle(tr(K.discovery.review_group))
        self._run_label.setText(tr(K.discovery.run))
        self._refresh_btn.setText(f"⟳  {tr(K.common.refresh)}")
        self._table_hint.setText(tr(K.discovery.toggle_hint))
        self._delete_btn.setText(f"🗑  {tr(K.discovery.delete_btn)}")
        self._cleanup_btn.setText(tr(K.discovery.cleanup_btn))
        self._load_btn.setText(f"➜  {tr(K.discovery.load_btn)}")

        self._table.setHorizontalHeaderLabels([
            tr(K.discovery.col_approved),
            tr(K.discovery.col_name),
            tr(K.discovery.col_domain),
            tr(K.discovery.col_status),
            tr(K.discovery.col_email),
            tr(K.discovery.col_ceo),
            tr(K.discovery.col_industry),
            tr(K.discovery.col_form),
        ])
        self._update_summary()
