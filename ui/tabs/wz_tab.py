"""WZ-Branchen tab: assign WZ 2025 industries to profiles on the live tree.

The tree shows every WZ 2025 position with the number of analysed companies
under it (main activity only, or any of their codes) and which profiles
target it. Checking a row assigns it to the profile chosen at the top; the
assignment is saved in that profile's ``profile.json`` by
:class:`~controllers.profile_wz_controller.ProfileWZController`, and the
campaign filters follow it (``assignments_changed``).

Counts arrive from the main window (:meth:`WZTab.set_result`), which reads
them off the GUI thread; this tab never touches the database.
"""
from __future__ import annotations

import logging
from typing import Optional

from PyQt6.QtCore import (
    QEasingCurve,
    QModelIndex,
    QPropertyAnimation,
    Qt,
    QTimer,
    QVariantAnimation,
    pyqtSignal,
)
from PyQt6.QtWidgets import (
    QAbstractItemView,
    QButtonGroup,
    QComboBox,
    QGraphicsOpacityEffect,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QSplitter,
    QStackedWidget,
    QTableView,
    QTabWidget,
    QTreeView,
    QVBoxLayout,
    QWidget,
)

from shared.i18n import tr
from shared.i18n_keys import K
from shared.wz_assignment import MATCH_ANY, MATCH_PRIMARY
from ui.theme import ThemeManager
from ui.widgets.campaign_filter_widget import wz_error_text
from ui.widgets.wz_breadcrumb import WZBreadcrumb
from ui.widgets.wz_matrix_model import ASSIGNED_ONLY, WZMatrixModel
from ui.widgets.wz_node_detail import WZNodeDetail
from ui.widgets.wz_tree_delegates import WZCountBarDelegate, WZProfileDotsDelegate
from ui.widgets.wz_tree_model import COL_COMPANIES, COL_NAME, COL_PROFILES, WZTreeModel
from ui.widgets.wz_tree_proxy import (
    FILTER_ALL,
    FILTER_PROFILE,
    FILTER_UNASSIGNED,
    WZTreeProxy,
)

logger = logging.getLogger(__name__)

#: Search debounce (ms).
SEARCH_DEBOUNCE_MS = 200
#: Drill-down fade (ms).
FADE_MS = 150
#: Highlight pulse after assigning a row (ms).
PULSE_MS = 900
#: Labels of the matrix levels 1-5, in combo-box order.
_LEVEL_KEYS = (
    K.wz_tree.level_1,
    K.wz_tree.level_2,
    K.wz_tree.level_3,
    K.wz_tree.level_4,
    K.wz_tree.level_5,
)


def _fmt(value: int) -> str:
    """German thousands separator."""
    return f"{value:,}".replace(",", ".")


class WZTab(QWidget):
    """The WZ-Branchen main tab.

    Signals:
        assignments_changed(str): A profile's assignment was saved (its UUID).
        refresh_requested(): The user asked to re-read the counts.

    Args:
        controller: ``ProfileWZController`` (reads and saves assignments).
        parent: Owner.
    """

    assignments_changed = pyqtSignal(str)
    refresh_requested = pyqtSignal()

    def __init__(self, controller, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._ctrl = controller
        self._profiles: list[tuple[str, str]] = []
        self._assignments: dict = {}
        self._result = None
        self._not_analysed: Optional[int] = None
        self._loading = False
        self._model = WZTreeModel(self)
        self._proxy = WZTreeProxy(self)
        self._proxy.setSourceModel(self._model)
        self._matrix = WZMatrixModel(self._model.count, self)
        self._matrix.toggle_requested.connect(self._on_assign)
        self._pulse_anim = QVariantAnimation(self)
        self._pulse_anim.setStartValue(1.0)
        self._pulse_anim.setEndValue(0.0)
        self._pulse_anim.setDuration(PULSE_MS)
        self._pulse_code = ""
        self._pulse_anim.valueChanged.connect(
            lambda value: self._model.set_pulse(self._pulse_code, float(value)))
        self._search_timer = QTimer(self)
        self._search_timer.setSingleShot(True)
        self._search_timer.setInterval(SEARCH_DEBOUNCE_MS)
        self._search_timer.timeout.connect(self._apply_search)
        self._build_ui()
        self._model.toggle_requested.connect(self._on_toggle)
        self.retranslate()

    # ------------------------------------------------------------------
    # Build
    # ------------------------------------------------------------------

    def _build_ui(self) -> None:
        """Top bar, progress line and the body (or the PostgreSQL notice)."""
        outer = QVBoxLayout(self)
        outer.addLayout(self._build_top_bar())
        self._error_label = QLabel()
        self._error_label.setWordWrap(True)
        self._error_label.setStyleSheet(
            f"color: {ThemeManager.instance().color('accent_red')}; font-weight: bold;")
        self._error_label.setVisible(False)
        outer.addWidget(self._error_label)
        outer.addLayout(self._build_progress_line())
        self._stack = QStackedWidget()
        self._notice = QLabel()
        self._notice.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._notice.setWordWrap(True)
        self._stack.addWidget(self._build_body())
        self._stack.addWidget(self._notice)
        outer.addWidget(self._stack, 1)

    def _build_top_bar(self) -> QVBoxLayout:
        """Two rows: profile, match mode, status; search, filter and count chips."""
        rows = QVBoxLayout()
        first, second = QHBoxLayout(), QHBoxLayout()
        self._profile_label = QLabel()
        self._profile_combo = QComboBox()
        self._profile_combo.currentIndexChanged.connect(self._on_profile_changed)
        self._match_label = QLabel()
        self._match_combo = QComboBox()
        self._match_combo.addItem("", MATCH_PRIMARY)
        self._match_combo.addItem("", MATCH_ANY)
        self._match_combo.activated.connect(self._on_match_changed)
        self._status = QLabel()
        self._refresh_btn = QPushButton("🔄")
        self._refresh_btn.setFixedWidth(36)
        self._refresh_btn.clicked.connect(self.refresh_requested)
        for widget in (self._profile_label, self._profile_combo, self._match_label,
                       self._match_combo):
            first.addWidget(widget)
        first.addStretch()
        first.addWidget(self._status)
        first.addWidget(self._refresh_btn)
        self._search = QLineEdit()
        self._search.setClearButtonEnabled(True)
        self._search.setMinimumWidth(220)
        self._search.textChanged.connect(lambda _text: self._search_timer.start())
        second.addWidget(self._search)
        self._filter_group = self._chip_group(
            second, (FILTER_ALL, FILTER_UNASSIGNED, FILTER_PROFILE), self._on_filter_changed)
        second.addSpacing(12)
        self._count_group = self._chip_group(
            second, (MATCH_PRIMARY, MATCH_ANY), self._on_count_mode_changed)
        second.addStretch()
        rows.addLayout(first)
        rows.addLayout(second)
        return rows

    def _chip_group(self, bar: QHBoxLayout, keys: tuple[str, ...], slot) -> QButtonGroup:
        """Exclusive checkable buttons; the first one starts checked."""
        group = QButtonGroup(self)
        group.setExclusive(True)
        for position, key in enumerate(keys):
            button = QPushButton()
            button.setCheckable(True)
            button.setChecked(position == 0)
            button.setProperty("key", key)
            group.addButton(button, position)
            bar.addWidget(button)
        group.idClicked.connect(lambda _id: slot())
        return group

    def _build_progress_line(self) -> QHBoxLayout:
        """"812.345 of 2.465.331 companies analysed" with a thin bar."""
        line = QHBoxLayout()
        self._progress_label = QLabel()
        self._progress_label.setStyleSheet("font-size: 11px; color: #888;")
        self._progress_bar = QProgressBar()
        self._progress_bar.setTextVisible(False)
        self._progress_bar.setMaximumHeight(4)
        self._progress_anim = QPropertyAnimation(self._progress_bar, b"value", self)
        self._progress_anim.setDuration(600)
        self._progress_anim.setEasingCurve(QEasingCurve.Type.OutCubic)
        line.addWidget(self._progress_label)
        line.addWidget(self._progress_bar, 1)
        return line

    def _build_body(self) -> QWidget:
        """Breadcrumb + sub-tabs (tree) on the left, details on the right."""
        splitter = QSplitter(Qt.Orientation.Horizontal)
        left = QWidget()
        layout = QVBoxLayout(left)
        layout.setContentsMargins(0, 0, 0, 0)
        self._breadcrumb = WZBreadcrumb()
        self._breadcrumb.node_clicked.connect(self._set_root)
        layout.addWidget(self._breadcrumb)
        self._subtabs = QTabWidget()
        self._subtabs.addTab(self._build_tree(), "")
        self._subtabs.addTab(self._build_matrix(), "")
        layout.addWidget(self._subtabs)
        self._detail = WZNodeDetail()
        self._detail.assign_requested.connect(self._on_assign)
        splitter.addWidget(left)
        splitter.addWidget(self._detail)
        splitter.setStretchFactor(0, 3)
        splitter.setStretchFactor(1, 1)
        return splitter

    def _build_tree(self) -> QTreeView:
        """The tree view with its delegates."""
        tree = QTreeView()
        tree.setModel(self._proxy)
        tree.setAnimated(True)
        tree.setUniformRowHeights(True)
        tree.setExpandsOnDoubleClick(False)
        tree.setSortingEnabled(True)
        tree.sortByColumn(COL_NAME, Qt.SortOrder.AscendingOrder)
        tree.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        header = tree.header()
        header.setSectionResizeMode(COL_NAME, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(COL_COMPANIES, QHeaderView.ResizeMode.Interactive)
        header.resizeSection(COL_COMPANIES, 170)
        header.resizeSection(COL_PROFILES, 110)
        header.setStretchLastSection(False)
        self._bar_delegate = WZCountBarDelegate(tree.viewport().update, tree)
        tree.setItemDelegateForColumn(COL_COMPANIES, self._bar_delegate)
        tree.setItemDelegateForColumn(COL_PROFILES, WZProfileDotsDelegate(tree))
        tree.doubleClicked.connect(self._drill_down)
        tree.selectionModel().currentChanged.connect(lambda cur, _prev: self._show_detail(cur))
        self._fade = QGraphicsOpacityEffect(tree)
        self._fade.setOpacity(1.0)
        tree.setGraphicsEffect(self._fade)
        self._fade_anim = QPropertyAnimation(self._fade, b"opacity", self)
        self._fade_anim.setDuration(FADE_MS)
        self._tree = tree
        return tree

    def _build_matrix(self) -> QWidget:
        """Level chooser and the profiles × nodes table."""
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 4, 0, 0)
        row = QHBoxLayout()
        self._level_label = QLabel()
        self._level_combo = QComboBox()
        for level in (1, 2, 3, 4, 5, ASSIGNED_ONLY):
            self._level_combo.addItem("", level)
        self._level_combo.currentIndexChanged.connect(
            lambda _pos: self._matrix.set_level(self._level_combo.currentData()))
        row.addWidget(self._level_label)
        row.addWidget(self._level_combo)
        row.addStretch()
        layout.addLayout(row)
        table = QTableView()
        table.setModel(self._matrix)
        table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        table.verticalHeader().setVisible(False)
        table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        table.selectionModel().currentChanged.connect(
            lambda cur, _prev: self._detail_for_code(self._matrix.code_at(cur.row())))
        layout.addWidget(table)
        self._matrix_view = table
        return page

    def matrix(self) -> WZMatrixModel:
        """The matrix model (for tests)."""
        return self._matrix

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def tree(self) -> QTreeView:
        """The tree view (for the main window and tests)."""
        return self._tree

    def model(self) -> WZTreeModel:
        """The source model."""
        return self._model

    def proxy(self) -> WZTreeProxy:
        """The filter proxy."""
        return self._proxy

    def selected_profile(self) -> str:
        """UUID of the profile the check boxes assign for ("" = none)."""
        return self._profile_combo.currentData() or ""

    def set_available(self, available: bool) -> None:
        """Show the tree, or the notice that WZ needs PostgreSQL."""
        self._stack.setCurrentIndex(0 if available else 1)
        for widget in (self._refresh_btn, self._search, self._match_combo):
            widget.setEnabled(available)
        self._show_assignment_error(self._assignments.get(self.selected_profile()))

    def set_profiles(self, profiles: list[tuple[str, str]], active_id: str) -> None:
        """Fill the profile combo; keep the chosen profile if it still exists.

        Args:
            profiles: ``(name, UUID)`` of every profile.
            active_id: The app's active profile (default choice).
        """
        current = self.selected_profile() or active_id
        self._profiles = list(profiles)
        self._profile_combo.blockSignals(True)
        self._profile_combo.clear()
        for name, profile_id in profiles:
            self._profile_combo.addItem(name, profile_id)
        position = self._profile_combo.findData(current)
        if position < 0:
            position = self._profile_combo.findData(active_id)
        self._profile_combo.setCurrentIndex(max(position, 0))
        self._profile_combo.blockSignals(False)
        self.reload_assignments()

    def show_profile(self, profile_id: str, only_profile: bool = True) -> None:
        """Select a profile, optionally with the filter "this profile".

        Args:
            profile_id: Profile UUID.
            only_profile: Switch the tree filter to the profile's rows.
        """
        position = self._profile_combo.findData(profile_id)
        if position >= 0:
            self._profile_combo.setCurrentIndex(position)
        if only_profile:
            self._filter_group.button(2).setChecked(True)
            self._on_filter_changed()

    def set_loading(self, loading: bool) -> None:
        """Mark a running count refresh in the status text."""
        self._loading = loading
        self._update_status()

    def set_result(self, result) -> None:
        """Show a freshly loaded ``WZCodeLoadResult`` (animated)."""
        self._loading = bool(getattr(result, "stale", False))
        self._result = result
        self._apply_counts(result.counts if result is not None else None)
        if result is not None and result.counts.not_analysed is not None:
            self._not_analysed = result.counts.not_analysed
        self._update_status()
        self._update_progress()

    def set_not_analysed(self, not_analysed: Optional[int]) -> None:
        """Update "not analysed yet" after the companies were reloaded."""
        if not_analysed is not None:
            self._not_analysed = not_analysed
            self._update_progress()

    def reload_assignments(self) -> None:
        """Re-read every profile's assignment and refresh checks and dots."""
        self._assignments = self._ctrl.all_assignments()
        names = {profile_id: name for name, profile_id in self._profiles}
        self._model.set_assignments(self._assignments, names, self.selected_profile())
        assignment = self._assignments.get(self.selected_profile())
        match = assignment.match if assignment is not None else MATCH_PRIMARY
        self._match_combo.setCurrentIndex(max(self._match_combo.findData(match), 0))
        self._show_assignment_error(assignment)
        self._proxy.set_mode(self._proxy.mode(), self.selected_profile())
        self._matrix.set_assignments(self._assignments, self._profiles)
        self._detail_for_code(self._detail.code())

    def _show_assignment_error(self, assignment) -> None:
        """Say when the selected profile's assignment is broken.

        A broken assignment selects no company; changing only the match
        mode would save it as "all industries", so the combo is disabled
        until a code is assigned again.
        """
        error = getattr(assignment, "error", "") if assignment is not None else ""
        self._error_label.setVisible(bool(error))
        self._match_combo.setEnabled(not error and self._stack.currentIndex() == 0)
        if error:
            self._error_label.setText(tr(K.wz_tree.invalid_notice).format(reason=wz_error_text(error)))

    # ------------------------------------------------------------------
    # Counts and status
    # ------------------------------------------------------------------

    def _apply_counts(self, counts) -> None:
        """Hand counts to the model, animating from the previous values."""
        old = self._model.counts_array()
        mode = self._count_group.checkedButton().property("key")
        self._model.set_counts(counts, mode)
        if old is not None and counts is not None:
            self._bar_delegate.start_transition(dict(zip(self._model.node_codes(), old.tolist())))
        if self._proxy.mode() == FILTER_UNASSIGNED:
            self._proxy.refresh()
        self._matrix.refresh_counts()

    def _update_status(self) -> None:
        """"Updated 14:32 · refreshing…"."""
        parts = []
        if self._result is not None:
            parts.append(tr(K.wz_tree.updated_at).format(
                time=self._result.loaded_at.strftime("%H:%M")))
        if self._loading or self._result is None:
            parts.append(tr(K.wz_tree.loading))
        self._status.setText(" · ".join(parts))

    def _update_progress(self) -> None:
        """"812.345 of 2.465.331 companies analysed" and the bar."""
        if self._result is None:
            self._progress_label.setText("")
            return
        counts = self._result.counts
        total = counts.companies + (self._not_analysed or 0)
        text = tr(K.wz_tree.progress).format(
            done=_fmt(counts.companies), total=_fmt(total))
        text += " · " + tr(K.wz_tree.refused).format(
            n=_fmt(counts.refused))
        if self._not_analysed is not None:
            text += " · " + tr(K.wz_tree.not_analysed).format(
                n=_fmt(self._not_analysed))
        self._progress_label.setText(text)
        self._progress_bar.setMaximum(max(total, 1))
        self._progress_anim.stop()
        self._progress_anim.setStartValue(self._progress_bar.value())
        self._progress_anim.setEndValue(counts.companies)
        self._progress_anim.start()

    # ------------------------------------------------------------------
    # Top-bar reactions
    # ------------------------------------------------------------------

    def _on_profile_changed(self, _position: int) -> None:
        """Show another profile's checks."""
        self.reload_assignments()

    def _on_match_changed(self, _position: int) -> None:
        """Save the profile's match mode."""
        profile_id = self.selected_profile()
        if not profile_id:
            return
        if self._save(lambda: self._ctrl.set_match(profile_id, self._match_combo.currentData())):
            self.assignments_changed.emit(profile_id)

    def _on_filter_changed(self) -> None:
        """All / unassigned / this profile."""
        mode = self._filter_group.checkedButton().property("key")
        self._proxy.set_mode(mode, self.selected_profile())
        if mode != FILTER_ALL:
            self._tree.expandAll()

    def _on_count_mode_changed(self) -> None:
        """Count main activity only, or every code."""
        self._apply_counts(self._result.counts if self._result is not None else None)
        self._show_detail(self._tree.currentIndex())

    def _apply_search(self) -> None:
        """Filter by the search text, expand and centre the first match."""
        self._proxy.set_query(self._search.text())
        if not self._proxy.query():
            self._tree.collapseAll()
            return
        self._tree.expandAll()
        first = self._proxy.first_match()
        if first.isValid():
            self._tree.scrollTo(first, QAbstractItemView.ScrollHint.PositionAtCenter)
            self._tree.setCurrentIndex(first)

    # ------------------------------------------------------------------
    # Assigning
    # ------------------------------------------------------------------

    def _on_toggle(self, code: str, on: bool) -> None:
        """[Signal: model.toggle_requested] Save one row for the profile."""
        profile_id = self.selected_profile()
        if profile_id:
            self._on_assign(profile_id, code, on)
            self._pulse(code)

    def _pulse(self, code: str) -> None:
        """Briefly highlight a row the user just (un)assigned."""
        self._pulse_anim.stop()
        self._model.set_pulse("", 0.0)
        self._pulse_code = code
        self._pulse_anim.start()

    def _on_assign(self, profile_id: str, code: str, on: bool) -> None:
        """Assign or unassign a code for any profile and refresh."""
        if self._save(lambda: self._ctrl.toggle(profile_id, code, on)):
            self.assignments_changed.emit(profile_id)

    def _save(self, action) -> bool:
        """Run a controller save; show a message instead of raising."""
        try:
            action()
        except Exception as exc:  # noqa: BLE001 - shown to the user, logged
            logger.exception("Saving the WZ assignment failed")
            QMessageBox.warning(self, tr(K.wz_tree.save_failed_title),
                                tr(K.wz_tree.save_failed)
                                .format(error=exc))
            return False
        finally:
            self.reload_assignments()
        return True

    # ------------------------------------------------------------------
    # Navigation
    # ------------------------------------------------------------------

    def _show_detail(self, index: QModelIndex) -> None:
        """Details of the current tree row in the side panel."""
        self._detail_for_code(self._proxy.code_at(index) if index.isValid() else "")

    def _detail_for_code(self, code: str) -> None:
        """Details of one code in the side panel."""
        counts = None
        if code and self._result is not None:
            counts = (self._model.count(code, mode=MATCH_PRIMARY),
                      self._model.count(code, mode=MATCH_ANY),
                      self._model.count(code, sites=True))
        self._detail.set_node(code, counts, self._assignments, self._profiles)

    def _drill_down(self, index: QModelIndex) -> None:
        """[Signal: doubleClicked] Make a row with children the tree root."""
        if index.isValid() and self._proxy.rowCount(index.sibling(index.row(), 0)) > 0:
            self._set_root(self._proxy.code_at(index))

    def _set_root(self, code: str) -> None:
        """Show the subtree of *code* ("" = whole tree), with a short fade."""
        root = QModelIndex()
        if code:
            root = self._proxy.mapFromSource(self._model.index_for(code))
            if not root.isValid():
                return
        self._tree.setRootIndex(root)
        self._breadcrumb.set_code(code)
        self._fade_anim.stop()
        self._fade_anim.setStartValue(0.2)
        self._fade_anim.setEndValue(1.0)
        self._fade_anim.start()

    # ------------------------------------------------------------------
    # i18n
    # ------------------------------------------------------------------

    def retranslate(self) -> None:
        """All texts in the current language."""
        self._profile_label.setText(tr(K.wz_tree.profile_label))
        self._match_label.setText(tr(K.wz_tree.match_label))
        self._match_combo.setItemText(0, tr(K.wz_tree.match_primary))
        self._match_combo.setItemText(1, tr(K.wz_tree.match_any))
        self._search.setPlaceholderText(tr(K.wz_tree.search_ph))
        for button, key in (
            (self._filter_group.button(0), K.wz_tree.filter_all),
            (self._filter_group.button(1), K.wz_tree.filter_unassigned),
            (self._filter_group.button(2), K.wz_tree.filter_profile),
            (self._count_group.button(0), K.wz_tree.count_primary),
            (self._count_group.button(1), K.wz_tree.count_any),
        ):
            button.setText(tr(key))
        self._refresh_btn.setToolTip(tr(K.wz_tree.refresh))
        self._show_assignment_error(self._assignments.get(self.selected_profile()))
        self._notice.setText(tr(K.wz_tree.no_postgres))
        self._subtabs.setTabText(0, tr(K.wz_tree.tab_tree))
        self._subtabs.setTabText(1, tr(K.wz_tree.tab_matrix))
        self._level_label.setText(tr(K.wz_tree.matrix_level))
        for position, key in enumerate(_LEVEL_KEYS):
            self._level_combo.setItemText(position, tr(key))
        self._level_combo.setItemText(5, tr(K.wz_tree.matrix_assigned_only))
        self._matrix.headerDataChanged.emit(Qt.Orientation.Horizontal, 0,
                                            max(self._matrix.columnCount() - 1, 0))
        self._breadcrumb.retranslate()
        self._detail.retranslate()
        self._update_status()
        self._update_progress()
        self._model.headerDataChanged.emit(Qt.Orientation.Horizontal, 0, 2)
